"""Thin backwards-compatible facade over ``fractalpus.routing.bandit_cells``.

Decomposed into cohesive cellular modules (each <= 400 LOC) while preserving
100% of public and internal symbol exports used by ``routing_economy.py``,
``scripts/routing_bandit.py``, ``intervention_credit.py``, ``bus/retire.py``,
and test suites.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
    _COMPLEXITY_MAP,
    normalize_complexity_bucket,
)

from fractalpus.routing.bandit_cells.models import (  # isort: skip
    _DEFAULT_GEAR_PRIORS,
    _EXT_TO_STACK,
    _MARKER_TO_STACK,
    BANDIT_GEARS,
    BanditContextKey,
    BanditObservation,
    BanditSelection,
    GearPosterior,
    _norm_token,
    infer_repo_stack,
)
from fractalpus.routing.bandit_cells.economy_models import (
    _TIER_COST_RANK,
    CRITICAL_THRESHOLD,
    DEFAULT_ARMS,
    DEFAULT_LEDGER_REL,
    DEFAULT_TIER_MODELS,
    ELEVATED_THRESHOLD,
    JEV_HOSTED_MODEL_ID,
    JEV_HOSTED_PROFILE,
    JEV_INPUT_USD_PER_1M_TOKENS,
    JEV_INPUT_USD_PER_TOKEN,
    JEV_OUTPUT_USD_PER_1M_TOKENS,
    JEV_OUTPUT_USD_PER_TOKEN,
    JEV_PRICING_PROFILE_NAME,
    ROUTINE_MAX_SCORE,
    VALID_TIERS,
    ArmSpec,
    HarnessKind,
    _default_tier_models,
    _extract_banned_policy,
    _load_config_loader_mod,
    _locked_append_jsonl,
    _normalize_str_list,
    _sha256_canonical,
    build_config_driven_arms,
    estimate_jev_hosted_cost_usd,
    filter_allowed_arms,
)
from fractalpus.routing.bandit_cells.ledger import _safe_float
from fractalpus.routing.bandit_cells.thompson_core import (
    ContextualThompsonBandit as _ContextualThompsonBanditCore,
)
from fractalpus.routing.thompson_reward_calibrator import (
    CalibratedArmPosterior,
    MergeOutcomeTelemetry,
    ThompsonRewardCalibrator,
)

if TYPE_CHECKING:
    from fractalpus.budget.ledger import (
        HOSTED_JEV_ENDPOINT,
        HOSTED_JEV_MODEL_ID,
        HOSTED_JEV_PRICING_BASIS,
        TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        estimate_hosted_jev_cost_usd,
    )
    from fractalpus.routing.bandit_cells.cli_helpers import (
        format_summary_text,
        rank_specialization_triples,
        record_outcome,
        resolve_tier_model,
        summarize_ledger,
    )
    from fractalpus.routing.bandit_cells.diff_risk import (
        _CRITICAL_KEYWORD_TOKENS,
        _DIFF_TEXT_RISK_PATTERNS,
        _HIGH_SEVERITY_DIFF_RULES,
        _LITERAL_NEWLINE_RE,
        _UNIFIED_DIFF_HEADER_RE,
        _UNIFIED_HUNK_HEADER_RE,
        _count_diff_lines,
        _is_control_plane_path,
        _is_doc_or_test_path,
        _normalize_diff_path,
        _parse_unified_diff,
        _split_literal_newlines,
    )
    from fractalpus.routing.bandit_cells.economy_core import (
        DiscountedLinUCB,
        LagrangianBudgetDual,
        RoutingDecision,
        RoutingEconomy,
    )
    from fractalpus.routing.bandit_cells.ledger import (
        _clamp_unit_float,
        _event_key,
        _has_nonempty_sha,
        _has_valid_pr_number,
        _has_verified_non_pr_receipt,
        _is_verified_outcome_row,
        _load_budget_actuals,
        _parse_strict_outcome_bool,
        _read_jsonl,
        _resolve_verified_pass_at_1,
        measured_cost,
        tier_outcome_rows,
    )
    from fractalpus.routing.bandit_cells.ledger_feedback_cell import (
        calibrate_outcome_reward,
        extract_verified_feedback_rows,
        replay_routing_ledger_feedback,
    )
    from fractalpus.routing.bandit_cells.receipts import (
        RoutingDecisionReceiptV1,
        TierOutcomeLedgerEntryV1,
    )
    from fractalpus.routing.bandit_cells.thompson_io import (
        rebuild_thompson_state_from_ledger,
    )
    from fractalpus.specialization.bai_racing import NormalMixtureBAIRacer


def _validate_finite_float(
    value: Any,
    name: str,
    *,
    allow_zero: bool = True,
    max_value: float | None = None,
) -> float:
    """Validate that *value* is a finite non-negative (or positive) real number."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, got bool {value!r}")  # noqa: TRY004
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if allow_zero:
        if parsed < 0.0:
            raise ValueError(f"{name} must be >= 0, got {parsed!r}")
    elif parsed <= 0.0:
        raise ValueError(f"{name} must be > 0, got {parsed!r}")
    if max_value is not None and parsed > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {parsed!r}")
    return parsed


def _validate_optional_seed(seed: Any) -> int | None:
    """Validate an optional integer seed for isolated ``random.Random(seed)``."""
    if seed is None:
        return None
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed must be an int or None, got {type(seed).__name__}: {seed!r}")  # noqa: TRY004
    return seed


@dataclass(frozen=True)
class EmpiricalOutcomeReceipt:
    """Empirical routing outcome receipt for closed-loop bandit updates."""

    gear: str
    pass_at_1: bool
    level: str = "L2"
    role: str = "builder"
    complexity_bucket: str = "medium"
    repo_stack: str = "unknown"
    verified_cost_usd: float | None = None
    latency_ms: float | None = None
    duration_s: float | None = None
    quality_score: float | None = None
    receipt_id: str = ""
    pr_number: int | None = None
    sha: str = ""
    source: str = "empirical_receipt"
    outcome_verified: bool = True
    ci_bounces: int = 0
    sniper_rescued: bool = False
    stalled: bool = False
    model: str = ""
    active_gear: str = ""
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if self.verified_cost_usd is not None:
            object.__setattr__(
                self,
                "verified_cost_usd",
                _validate_finite_float(self.verified_cost_usd, "verified_cost_usd"),
            )
        if self.latency_ms is not None:
            object.__setattr__(
                self,
                "latency_ms",
                _validate_finite_float(self.latency_ms, "latency_ms"),
            )
        if self.duration_s is not None:
            object.__setattr__(
                self,
                "duration_s",
                _validate_finite_float(self.duration_s, "duration_s"),
            )
        if self.quality_score is not None:
            object.__setattr__(
                self,
                "quality_score",
                _validate_finite_float(self.quality_score, "quality_score", max_value=1.0),
            )

    def effective_latency_s(self) -> float | None:
        if self.duration_s is not None and math.isfinite(self.duration_s) and self.duration_s >= 0.0:
            return float(self.duration_s)
        if self.latency_ms is not None and math.isfinite(self.latency_ms) and self.latency_ms >= 0.0:
            return float(self.latency_ms) / 1000.0
        return None

    def effective_quality_score(self) -> float:
        if self.quality_score is not None and math.isfinite(self.quality_score):
            return max(0.0, min(1.0, float(self.quality_score)))
        return self.effective_reward()

    def effective_reward(self) -> float:
        """Return 1.0 only for verified first-pass green receipts without stalls, rescues, or CI bounces."""
        if (
            self.outcome_verified
            and self.pass_at_1
            and self.ci_bounces == 0
            and not self.sniper_rescued
            and not self.stalled
        ):
            return 1.0
        return 0.0

    def dedup_key(self) -> str:
        rid = str(self.receipt_id or "").strip()
        if rid:
            return f"receipt:{rid}"
        sha_norm = str(self.sha or "").strip().lower()
        if self.pr_number is not None or sha_norm:
            return f"pr:{self.pr_number or 0}:{sha_norm}"
        canonical = {
            "gear": str(self.gear or "").strip().lower(),
            "pass_at_1": bool(self.pass_at_1),
            "level": str(self.level or "L2"),
            "role": str(self.role or "builder"),
            "complexity_bucket": str(self.complexity_bucket or "medium"),
            "repo_stack": str(self.repo_stack or "unknown"),
            "verified_cost_usd": self.verified_cost_usd,
            "latency_ms": self.latency_ms,
            "duration_s": self.duration_s,
            "quality_score": self.quality_score,
            "source": str(self.source or "empirical_receipt"),
        }
        return f"sha256:{_sha256_canonical(canonical)}"

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> EmpiricalOutcomeReceipt:
        raw_gear = payload.get("gear") if payload.get("gear") is not None else payload.get("active_gear")
        if raw_gear is None:
            raw_gear = payload.get("tier", "")
        gear = str(raw_gear or "").strip().lower()
        active_gear = str(payload.get("active_gear") or gear).strip().lower()
        model = str(payload.get("model") or payload.get("selected_model") or "").strip()
        timestamp_utc = str(payload.get("timestamp_utc") or "").strip()
        pass_at_1 = bool(payload.get("pass_at_1", False))
        raw_cost = (
            payload.get("verified_cost_usd")
            if payload.get("verified_cost_usd") is not None
            else payload.get("cost_usd")
        )
        raw_duration = (
            payload.get("duration_s")
            if payload.get("duration_s") is not None
            else payload.get("latency_s")
        )
        raw_pr = payload.get("pr_number")
        pr_number: int | None = None
        if raw_pr is not None and str(raw_pr).strip() != "":
            pr_number = int(raw_pr)
        return cls(
            gear=gear,
            pass_at_1=pass_at_1,
            level=str(payload.get("level") or "L2"),
            role=str(payload.get("role") or "builder"),
            complexity_bucket=str(payload.get("complexity_bucket") or "medium"),
            repo_stack=str(payload.get("repo_stack") or "unknown"),
            verified_cost_usd=_safe_float(raw_cost),
            latency_ms=_safe_float(payload.get("latency_ms")),
            duration_s=_safe_float(raw_duration),
            quality_score=_safe_float(payload.get("quality_score")),
            receipt_id=str(payload.get("receipt_id") or ""),
            pr_number=pr_number,
            sha=str(payload.get("sha") or ""),
            source=str(payload.get("source") or "empirical_receipt"),
            model=model,
            active_gear=active_gear,
            timestamp_utc=timestamp_utc,
        )


@dataclass(frozen=True)
class ParetoPosteriorSnapshot:
    """Pareto-ranked posterior summary for a single gear in a resolved context."""

    gear: str
    observations: int
    mean_pass_at_1: float
    mean_quality_score: float
    mean_latency_s: float
    mean_verified_cost_usd: float
    pareto_optimal: bool
    pareto_rank: int
    context_key: str


class ContextualThompsonBandit(_ContextualThompsonBanditCore):
    """Contextual Thompson Sampling bandit facade preserving module identity."""

    def __init__(
        self,
        *args: Any,
        seed: int | None = None,
        reward_calibrator: ThompsonRewardCalibrator | None = None,
        **kwargs: Any,
    ) -> None:
        self._default_seed: int | None = _validate_optional_seed(seed)
        if "prior_alpha" in kwargs:
            kwargs["prior_alpha"] = _validate_finite_float(
                kwargs["prior_alpha"], "prior_alpha", allow_zero=False
            )
        if "prior_beta" in kwargs:
            kwargs["prior_beta"] = _validate_finite_float(
                kwargs["prior_beta"], "prior_beta", allow_zero=False
            )
        for non_neg_key in (
            "cost_floor",
            "latency_floor",
            "utility_floor",
            "cost_weight",
            "latency_weight",
        ):
            if non_neg_key in kwargs:
                kwargs[non_neg_key] = _validate_finite_float(
                    kwargs[non_neg_key], non_neg_key, allow_zero=True
                )
        super().__init__(*args, **kwargs)
        self._reward_calibrator: ThompsonRewardCalibrator = (
            reward_calibrator
            if reward_calibrator is not None
            else ThompsonRewardCalibrator(
                prior_alpha=self.prior_alpha,
                prior_beta=self.prior_beta,
            )
        )
        self._ingested_receipt_keys: set[str] = set()
        self._empirical_receipts: dict[str, EmpiricalOutcomeReceipt] = {}
        self._quality_stats: dict[tuple[BanditContextKey, str], list[float]] = {}
        self._state_version: int = 0
        self.invalid_lines_skipped: int = 0
        self.verified_samples: int = 0
        self._pareto_snapshot_cache: dict[
            tuple[str, str, str, str, tuple[str, ...] | None],
            tuple[int, tuple[ParetoPosteriorSnapshot, ...]],
        ] = {}

    @property
    def calibrator(self) -> ThompsonRewardCalibrator:
        return self._reward_calibrator

    def calibrated_pareto_frontier(
        self, arms: Sequence[str] | None = None
    ) -> tuple[CalibratedArmPosterior, ...]:
        return self._reward_calibrator.pareto_frontier(arms=arms)

    def save_calibrator_state(self, path: Path | str) -> Path:
        return self._reward_calibrator.save(path)

    def load_calibrator_state(self, path: Path | str) -> ThompsonRewardCalibrator:
        self._reward_calibrator = ThompsonRewardCalibrator.load(path)
        self._state_version += 1
        if getattr(self, "_ops_dir", None) is not None:
            self.persist_thompson_state()
        return self._reward_calibrator

    def observe(self, obs: BanditObservation) -> None:
        if obs.cost_usd is not None:
            _validate_finite_float(obs.cost_usd, "obs.cost_usd", allow_zero=True)
        if obs.latency_s is not None:
            _validate_finite_float(obs.latency_s, "obs.latency_s", allow_zero=True)
        super().observe(obs)
        self._reward_calibrator.record(
            MergeOutcomeTelemetry(
                arm=str(obs.gear or "unknown").strip().lower(),
                passed=bool(obs.pass_at_1),
                latency_s=float(obs.latency_s) if obs.latency_s is not None else 0.0,
                cost_usd=float(obs.cost_usd) if obs.cost_usd is not None else 0.0,
                merged=bool(obs.pass_at_1),
                outcome_verified=True,
                pass_at_1=bool(obs.pass_at_1),
            )
        )
        self._state_version += 1
        if getattr(self, "_ops_dir", None) is not None:
            self.persist_thompson_state()

    def sync_feedback_from_routing_ledger(self, ledger_path: Path | str) -> dict[str, Any]:
        """Replay verified outcomes from ``routing_ledger.jsonl`` into this bandit and calibrator."""
        from fractalpus.routing.bandit_cells.ledger_feedback_cell import (
            replay_routing_ledger_feedback,
        )

        return replay_routing_ledger_feedback(
            ledger_path,
            bandit=self,
            calibrator=self._reward_calibrator,
        )

    def build_routing_economy(self, **kwargs: Any) -> RoutingEconomy:
        """Lazily construct a ``RoutingEconomy`` bound to the economy core cell."""
        from fractalpus.routing.bandit_cells.economy_core import RoutingEconomy

        return RoutingEconomy(**kwargs)

    def select(self, *args: Any, **kwargs: Any) -> BanditSelection:
        if "seed" in kwargs:
            kwargs["seed"] = _validate_optional_seed(kwargs["seed"])
        elif self._default_seed is not None:
            kwargs["seed"] = self._default_seed
        if kwargs.get("cost_weight") is not None:
            kwargs["cost_weight"] = _validate_finite_float(
                kwargs["cost_weight"], "cost_weight", allow_zero=True
            )
        if kwargs.get("latency_weight") is not None:
            kwargs["latency_weight"] = _validate_finite_float(
                kwargs["latency_weight"], "latency_weight", allow_zero=True
            )
        if kwargs.get("epistemic_uncertainty") is not None:
            _validate_finite_float(
                kwargs["epistemic_uncertainty"], "epistemic_uncertainty", allow_zero=True
            )
        if self._reward_calibrator.total_observations > 0:
            self._reward_calibrator.pareto_frontier()
        return super().select(*args, **kwargs)

    def ingest_empirical_receipt(
        self, receipt: EmpiricalOutcomeReceipt | Mapping[str, Any]
    ) -> bool:
        r = (
            receipt
            if isinstance(receipt, EmpiricalOutcomeReceipt)
            else EmpiricalOutcomeReceipt.from_mapping(receipt)
        )
        if not r.outcome_verified:
            return False
        key = r.dedup_key()
        if key in self._ingested_receipt_keys:
            return False
        gear = str(r.gear or r.active_gear or "").strip().lower()
        effective_pass = r.effective_reward() >= 1.0
        self.observe(
            BanditObservation(
                gear=gear,
                level=r.level,
                role=r.role,
                complexity_bucket=r.complexity_bucket,
                repo_stack=r.repo_stack,
                pass_at_1=effective_pass,
                cost_usd=r.verified_cost_usd,
                latency_s=r.effective_latency_s(),
                conversation_id=key,
                source=r.source,
            )
        )
        self.verified_samples += 1
        self._ingested_receipt_keys.add(key)
        self._empirical_receipts[key] = r
        ctx = BanditContextKey(
            level=_norm_token(r.level, "*"),
            role=_norm_token(r.role, "*"),
            complexity_bucket=normalize_complexity_bucket(r.complexity_bucket),
            repo_stack=_norm_token(r.repo_stack, "unknown"),
        )
        q_score = r.effective_quality_score()
        for ctx_key in ctx.backoff_chain():
            stats = self._quality_stats.setdefault((ctx_key, gear), [0.0, 0.0])
            stats[0] += 1.0
            stats[1] += q_score
        return True

    def ingest_empirical_receipts(
        self, receipts: Iterable[EmpiricalOutcomeReceipt | Mapping[str, Any]]
    ) -> dict[str, int]:
        ingested = 0
        deduplicated = 0
        for item in receipts:
            if self.ingest_empirical_receipt(item):
                ingested += 1
            else:
                deduplicated += 1
        return {
            "ingested": ingested,
            "deduplicated": deduplicated,
            "total_ingested_receipts": len(self._ingested_receipt_keys),
        }

    def pareto_posterior_snapshot(
        self,
        *,
        level: str = "L2",
        role: str = "builder",
        complexity_bucket: str = "medium",
        repo_stack: str = "unknown",
        gears: Sequence[str] | None = None,
    ) -> tuple[ParetoPosteriorSnapshot, ...]:
        norm_level = _norm_token(level, "*")
        norm_role = _norm_token(role, "*")
        norm_complexity = normalize_complexity_bucket(complexity_bucket)
        norm_stack = _norm_token(repo_stack, "unknown")
        target_gears = (
            tuple(str(g).strip().lower() for g in gears)
            if gears is not None
            else None
        )
        cache_key = (norm_level, norm_role, norm_complexity, norm_stack, target_gears)
        cached = self._pareto_snapshot_cache.get(cache_key)
        if cached is not None and cached[0] == self._state_version:
            return cached[1]

        ctx = BanditContextKey(
            level=norm_level,
            role=norm_role,
            complexity_bucket=norm_complexity,
            repo_stack=norm_stack,
        )
        resolved_key = ctx
        for candidate_key in ctx.backoff_chain():
            bucket = self._posteriors.get(candidate_key)
            if bucket and any(p.observations > 0 for p in bucket.values()):
                resolved_key = candidate_key
                break

        effective_gears = target_gears if target_gears is not None else self.default_gears
        bucket = self._posteriors.get(resolved_key, {})
        prior_denom = self.prior_alpha + self.prior_beta
        prior_pass = self.prior_alpha / prior_denom if prior_denom > 0.0 else 0.5

        raw_rows: list[dict[str, Any]] = []
        for gear in effective_gears:
            post = bucket.get(gear)
            prior_cost, prior_latency = self._gear_prior(gear)
            if post is not None:
                observations = post.observations
                mean_pass_at_1 = post.mean_pass_prob
                mean_verified_cost_usd = (
                    post.mean_cost_usd if post.cost_count > 0 else prior_cost
                )
                mean_latency_s = (
                    post.mean_latency_s if post.latency_count > 0 else prior_latency
                )
            else:
                observations = 0
                mean_pass_at_1 = prior_pass
                mean_verified_cost_usd = prior_cost
                mean_latency_s = prior_latency

            q_stat = self._quality_stats.get((resolved_key, gear))
            mean_quality_score = (
                q_stat[1] / q_stat[0]
                if q_stat is not None and q_stat[0] > 0.0
                else mean_pass_at_1
            )
            raw_rows.append(
                {
                    "gear": gear,
                    "observations": observations,
                    "mean_pass_at_1": mean_pass_at_1,
                    "mean_quality_score": mean_quality_score,
                    "mean_latency_s": mean_latency_s,
                    "mean_verified_cost_usd": mean_verified_cost_usd,
                }
            )

        snapshots: list[ParetoPosteriorSnapshot] = []
        context_key_str = resolved_key.as_str()
        for idx, row in enumerate(raw_rows):
            dominated = False
            for jdx, other in enumerate(raw_rows):
                if idx == jdx:
                    continue
                if (
                    other["mean_pass_at_1"] >= row["mean_pass_at_1"]
                    and other["mean_quality_score"] >= row["mean_quality_score"]
                    and other["mean_latency_s"] <= row["mean_latency_s"]
                    and other["mean_verified_cost_usd"] <= row["mean_verified_cost_usd"]
                    and (
                        other["mean_pass_at_1"] > row["mean_pass_at_1"]
                        or other["mean_quality_score"] > row["mean_quality_score"]
                        or other["mean_latency_s"] < row["mean_latency_s"]
                        or other["mean_verified_cost_usd"] < row["mean_verified_cost_usd"]
                    )
                ):
                    dominated = True
                    break
            pareto_optimal = not dominated
            snapshots.append(
                ParetoPosteriorSnapshot(
                    gear=row["gear"],
                    observations=row["observations"],
                    mean_pass_at_1=row["mean_pass_at_1"],
                    mean_quality_score=row["mean_quality_score"],
                    mean_latency_s=row["mean_latency_s"],
                    mean_verified_cost_usd=row["mean_verified_cost_usd"],
                    pareto_optimal=pareto_optimal,
                    pareto_rank=1 if pareto_optimal else 2,
                    context_key=context_key_str,
                )
            )

        snapshots.sort(
            key=lambda s: (
                s.pareto_rank,
                -s.mean_quality_score,
                -s.mean_pass_at_1,
                s.mean_verified_cost_usd,
                s.mean_latency_s,
                s.gear,
            )
        )
        result = tuple(snapshots)
        self._pareto_snapshot_cache[cache_key] = (self._state_version, result)
        return result

__all__ = [
    "BANDIT_GEARS",
    "CRITICAL_THRESHOLD",
    "DEFAULT_ARMS",
    "DEFAULT_LEDGER_REL",
    "DEFAULT_TIER_MODELS",
    "ELEVATED_THRESHOLD",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "JEV_HOSTED_MODEL_ID",
    "JEV_HOSTED_PROFILE",
    "JEV_INPUT_USD_PER_1M_TOKENS",
    "JEV_INPUT_USD_PER_TOKEN",
    "JEV_OUTPUT_USD_PER_1M_TOKENS",
    "JEV_OUTPUT_USD_PER_TOKEN",
    "JEV_PRICING_PROFILE_NAME",
    "ROUTINE_MAX_SCORE",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "VALID_TIERS",
    "_COMPLEXITY_MAP",
    "_CRITICAL_KEYWORD_TOKENS",
    "_DEFAULT_GEAR_PRIORS",
    "_DIFF_TEXT_RISK_PATTERNS",
    "_EXT_TO_STACK",
    "_HIGH_SEVERITY_DIFF_RULES",
    "_LITERAL_NEWLINE_RE",
    "_MARKER_TO_STACK",
    "_TIER_COST_RANK",
    "_UNIFIED_DIFF_HEADER_RE",
    "_UNIFIED_HUNK_HEADER_RE",
    "ArmSpec",
    "BanditContextKey",
    "BanditObservation",
    "BanditSelection",
    "CalibratedArmPosterior",
    "ContextualThompsonBandit",
    "DiscountedLinUCB",
    "EmpiricalOutcomeReceipt",
    "GearPosterior",
    "HarnessKind",
    "LagrangianBudgetDual",
    "MergeOutcomeTelemetry",
    "NormalMixtureBAIRacer",
    "ParetoPosteriorSnapshot",
    "RoutingDecision",
    "RoutingDecisionReceiptV1",
    "RoutingEconomy",
    "ThompsonRewardCalibrator",
    "TierOutcomeLedgerEntryV1",
    "_clamp_unit_float",
    "_count_diff_lines",
    "_default_tier_models",
    "_event_key",
    "_extract_banned_policy",
    "_has_nonempty_sha",
    "_has_valid_pr_number",
    "_has_verified_non_pr_receipt",
    "_is_control_plane_path",
    "_is_doc_or_test_path",
    "_is_verified_outcome_row",
    "_load_budget_actuals",
    "_load_config_loader_mod",
    "_locked_append_jsonl",
    "_norm_token",
    "_normalize_diff_path",
    "_normalize_str_list",
    "_parse_strict_outcome_bool",
    "_parse_unified_diff",
    "_read_jsonl",
    "_resolve_verified_pass_at_1",
    "_safe_float",
    "_sha256_canonical",
    "_split_literal_newlines",
    "build_config_driven_arms",
    "calibrate_outcome_reward",
    "emit_routing_decision_receipt",
    "emit_tier_outcome_entry",
    "estimate_hosted_jev_cost_usd",
    "estimate_jev_hosted_cost_usd",
    "extract_verified_feedback_rows",
    "filter_allowed_arms",
    "format_summary_text",
    "infer_repo_stack",
    "measured_cost",
    "normalize_complexity_bucket",
    "rank_specialization_triples",
    "rebuild_thompson_state_from_ledger",
    "recommend_tier",
    "record_outcome",
    "replay_routing_ledger_feedback",
    "resolve_tier_model",
    "routing_bandit_main",
    "score_diff_risk",
    "summarize_ledger",
    "tier_outcome_rows",
]

_LAZY_EXPORTS: dict[str, str] = {
    "HOSTED_JEV_ENDPOINT": "fractalpus.budget.ledger",
    "HOSTED_JEV_MODEL_ID": "fractalpus.budget.ledger",
    "HOSTED_JEV_PRICING_BASIS": "fractalpus.budget.ledger",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M": "fractalpus.budget.ledger",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M": "fractalpus.budget.ledger",
    "estimate_hosted_jev_cost_usd": "fractalpus.budget.ledger",
    "format_summary_text": "fractalpus.routing.bandit_cells.cli_helpers",
    "rank_specialization_triples": "fractalpus.routing.bandit_cells.cli_helpers",
    "record_outcome": "fractalpus.routing.bandit_cells.cli_helpers",
    "resolve_tier_model": "fractalpus.routing.bandit_cells.cli_helpers",
    "summarize_ledger": "fractalpus.routing.bandit_cells.cli_helpers",
    "_CRITICAL_KEYWORD_TOKENS": "fractalpus.routing.bandit_cells.diff_risk",
    "_DIFF_TEXT_RISK_PATTERNS": "fractalpus.routing.bandit_cells.diff_risk",
    "_HIGH_SEVERITY_DIFF_RULES": "fractalpus.routing.bandit_cells.diff_risk",
    "_LITERAL_NEWLINE_RE": "fractalpus.routing.bandit_cells.diff_risk",
    "_UNIFIED_DIFF_HEADER_RE": "fractalpus.routing.bandit_cells.diff_risk",
    "_UNIFIED_HUNK_HEADER_RE": "fractalpus.routing.bandit_cells.diff_risk",
    "_count_diff_lines": "fractalpus.routing.bandit_cells.diff_risk",
    "_is_control_plane_path": "fractalpus.routing.bandit_cells.diff_risk",
    "_is_doc_or_test_path": "fractalpus.routing.bandit_cells.diff_risk",
    "_normalize_diff_path": "fractalpus.routing.bandit_cells.diff_risk",
    "_parse_unified_diff": "fractalpus.routing.bandit_cells.diff_risk",
    "_split_literal_newlines": "fractalpus.routing.bandit_cells.diff_risk",
    "DiscountedLinUCB": "fractalpus.routing.bandit_cells.economy_core",
    "LagrangianBudgetDual": "fractalpus.routing.bandit_cells.economy_core",
    "RoutingDecision": "fractalpus.routing.bandit_cells.economy_core",
    "RoutingEconomy": "fractalpus.routing.bandit_cells.economy_core",
    "_clamp_unit_float": "fractalpus.routing.bandit_cells.ledger",
    "_event_key": "fractalpus.routing.bandit_cells.ledger",
    "_has_nonempty_sha": "fractalpus.routing.bandit_cells.ledger",
    "_has_valid_pr_number": "fractalpus.routing.bandit_cells.ledger",
    "_has_verified_non_pr_receipt": "fractalpus.routing.bandit_cells.ledger",
    "_is_verified_outcome_row": "fractalpus.routing.bandit_cells.ledger",
    "_load_budget_actuals": "fractalpus.routing.bandit_cells.ledger",
    "_parse_strict_outcome_bool": "fractalpus.routing.bandit_cells.ledger",
    "_read_jsonl": "fractalpus.routing.bandit_cells.ledger",
    "_resolve_verified_pass_at_1": "fractalpus.routing.bandit_cells.ledger",
    "measured_cost": "fractalpus.routing.bandit_cells.ledger",
    "tier_outcome_rows": "fractalpus.routing.bandit_cells.ledger",
    "calibrate_outcome_reward": "fractalpus.routing.bandit_cells.ledger_feedback_cell",
    "extract_verified_feedback_rows": "fractalpus.routing.bandit_cells.ledger_feedback_cell",
    "replay_routing_ledger_feedback": "fractalpus.routing.bandit_cells.ledger_feedback_cell",
    "RoutingDecisionReceiptV1": "fractalpus.routing.bandit_cells.receipts",
    "TierOutcomeLedgerEntryV1": "fractalpus.routing.bandit_cells.receipts",
    "rebuild_thompson_state_from_ledger": "fractalpus.routing.bandit_cells.thompson_io",
    "NormalMixtureBAIRacer": "fractalpus.specialization.bai_racing",
}


def recommend_tier(
    ledger_path: str | Path | None,
    task_features: Mapping[str, Any] | None = None,
    *,
    min_samples: int = 3,
    default_tier: str = "worker",
    shadow_mode: bool | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """Lazily delegate tier recommendation to ``bandit_cells.cli_helpers``."""
    from fractalpus.routing.bandit_cells.cli_helpers import (
        recommend_tier as _recommend_tier,
    )

    return _recommend_tier(
        ledger_path,
        task_features,
        min_samples=min_samples,
        default_tier=default_tier,
        shadow_mode=shadow_mode,
        config=config,
        is_child=is_child,
        **kwargs,
    )


def routing_bandit_main(argv: Sequence[str] | None = None) -> int:
    """Lazily delegate CLI entrypoint to ``bandit_cells.cli_helpers``."""
    from fractalpus.routing.bandit_cells.cli_helpers import (
        routing_bandit_main as _routing_bandit_main,
    )

    return _routing_bandit_main(argv)


def score_diff_risk(
    files: Iterable[str | Path],
    *,
    diff_text: str | None = None,
    diff_lines: int | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Lazily delegate diff risk scoring to ``bandit_cells.diff_risk``."""
    from fractalpus.routing.bandit_cells.diff_risk import (
        score_diff_risk as _score_diff_risk,
    )

    return _score_diff_risk(
        files,
        diff_text=diff_text,
        diff_lines=diff_lines,
        use_jev=use_jev,
    )


def emit_routing_decision_receipt(
    path: str | Path,
    receipt: RoutingDecisionReceiptV1,
) -> dict[str, Any]:
    """Lazily delegate routing decision receipt emission to ``bandit_cells.receipts``."""
    from fractalpus.routing.bandit_cells.receipts import (
        emit_routing_decision_receipt as _emit_routing_decision_receipt,
    )

    return _emit_routing_decision_receipt(path, receipt)


def emit_tier_outcome_entry(
    path: str | Path,
    entry: TierOutcomeLedgerEntryV1,
) -> dict[str, Any]:
    """Lazily delegate tier outcome emission to ``bandit_cells.receipts``."""
    from fractalpus.routing.bandit_cells.receipts import (
        emit_tier_outcome_entry as _emit_tier_outcome_entry,
    )

    return _emit_tier_outcome_entry(path, entry)


def __getattr__(name: str) -> Any:
    mod_path = _LAZY_EXPORTS.get(name)
    if mod_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(mod_path), name)
    globals()[name] = value
    return value
