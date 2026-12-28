"""Contextual Thompson Sampling bandit for Fractalpus gear routing.

Pure Python 3.10+ stdlib implementation with:
- Hierarchical backoff over ``(level, role, complexity_bucket, repo_stack)``.
- Beta(alpha, beta) pass@1 posteriors and Welford online cost/latency tracking.
- Pareto dominance pruning over candidate gears with sufficient observations.
- Ingestion from ``.ops/budget_ledger.db``, ``.ops/tier_outcomes.jsonl``,
  ``.ops/specialization/role_outcomes.jsonl``, and ``.ops/role_outcomes.jsonl``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
import random
import re
import sqlite3
import tempfile
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.jev_features import (
    RoutingFeatureVectorV1,
    extract_routing_feature_vector,
)
from fractalpus.specialization.bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    NormalMixtureBAIRacer,
    parse_bai_arm_key,
)
from fractalpus.specialization.personas import (
    MAKINO_SAKAI_A2_ORION,
    RLHF_AGREEABLE_BASELINE,
    BigFiveVector,
    compile_persona_prompt,
)

BANDIT_GEARS: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")

_DEFAULT_GEAR_PRIORS: dict[str, tuple[float, float]] = {
    "eco": (0.02, 20.0),
    "cruise": (0.05, 35.0),
    "high": (0.12, 55.0),
    "overdrive": (0.25, 80.0),
}

_COMPLEXITY_MAP: dict[str, str] = {
    "eco": "low",
    "low": "low",
    "cruise": "medium",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "overdrive": "critical",
    "critical": "critical",
}

_EXT_TO_STACK: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".rs": "rust",
    ".ts": "ts",
    ".tsx": "ts",
    ".mts": "ts",
    ".cts": "ts",
    ".js": "ts",
    ".jsx": "ts",
    ".mjs": "ts",
    ".cjs": "ts",
}

_MARKER_TO_STACK: tuple[tuple[str, str], ...] = (
    ("pyproject.toml", "python"),
    ("setup.py", "python"),
    ("setup.cfg", "python"),
    ("requirements.txt", "python"),
    ("Cargo.toml", "rust"),
    ("tsconfig.json", "ts"),
    ("package.json", "ts"),
)


def normalize_complexity_bucket(value: str | None) -> str:
    """Normalize a complexity/gear label to ``low|medium|high|critical``."""
    if value is None:
        return "medium"
    norm = str(value).strip().lower()
    return _COMPLEXITY_MAP.get(norm, "medium")


def _norm_token(value: str | None, default: str = "*") -> str:
    if value is None:
        return default
    norm = str(value).strip().lower()
    return norm if norm else default


def infer_repo_stack(
    owned_globs: Sequence[str] | str | None = None,
    cwd: str | Path | None = None,
) -> str:
    """Lightweight stack inference returning ``python|rust|ts|polyglot|unknown``.

    Checks file extensions in *owned_globs* first, then top-level marker files
    in *cwd*. Avoids full-tree walks.
    """
    stacks: set[str] = set()

    if owned_globs:
        globs: Sequence[str] = (owned_globs,) if isinstance(owned_globs, str) else owned_globs
        for raw in globs:
            text = str(raw or "").strip().lower()
            if not text:
                continue
            for ext, stack in _EXT_TO_STACK.items():
                if text.endswith(ext) or f"{ext} " in text or f"{ext}," in text:
                    stacks.add(stack)

    if not stacks and cwd is not None:
        root = Path(cwd)
        if root.is_dir():
            for marker, stack in _MARKER_TO_STACK:
                try:
                    if (root / marker).exists():
                        stacks.add(stack)
                except OSError:
                    continue

    if not stacks:
        return "unknown"
    if len(stacks) == 1:
        return next(iter(stacks))
    return "polyglot"


@dataclass(frozen=True)
class BanditContextKey:
    """Four-part routing context key with hierarchical backoff."""

    level: str
    role: str
    complexity_bucket: str
    repo_stack: str

    def as_str(self) -> str:
        return f"{self.level}|{self.role}|{self.complexity_bucket}|{self.repo_stack}"

    def as_tuple(self) -> tuple[str, str, str, str]:
        return (self.level, self.role, self.complexity_bucket, self.repo_stack)

    def backoff_chain(self) -> tuple[BanditContextKey, ...]:
        """Return ordered backoff keys from most specific to most general."""
        candidates = (
            BanditContextKey(self.level, self.role, self.complexity_bucket, self.repo_stack),
            BanditContextKey(self.level, self.role, self.complexity_bucket, "*"),
            BanditContextKey(self.level, "*", self.complexity_bucket, "*"),
            BanditContextKey("*", "*", self.complexity_bucket, "*"),
        )
        seen: set[tuple[str, str, str, str]] = set()
        out: list[BanditContextKey] = []
        for key in candidates:
            t = key.as_tuple()
            if t not in seen:
                seen.add(t)
                out.append(key)
        return tuple(out)


@dataclass
class GearPosterior:
    """Beta pass@1 posterior and Welford online stats for cost and latency."""

    gear: str
    alpha: float = 2.0
    beta: float = 1.0
    observations: int = 0
    cost_count: int = 0
    mean_cost_usd: float = 0.0
    m2_cost: float = 0.0
    latency_count: int = 0
    mean_latency_s: float = 0.0
    m2_latency: float = 0.0

    @property
    def mean_pass_prob(self) -> float:
        denom = self.alpha + self.beta
        return self.alpha / denom if denom > 0.0 else 0.5

    @property
    def std_cost_usd(self) -> float:
        if self.cost_count < 2:
            return 0.0
        return math.sqrt(max(0.0, self.m2_cost / (self.cost_count - 1)))

    @property
    def std_latency_s(self) -> float:
        if self.latency_count < 2:
            return 0.0
        return math.sqrt(max(0.0, self.m2_latency / (self.latency_count - 1)))

    def update(
        self,
        *,
        pass_at_1: bool,
        cost_usd: float | None = None,
        latency_s: float | None = None,
    ) -> None:
        self.observations += 1
        if pass_at_1:
            self.alpha += 1.0
        else:
            self.beta += 1.0

        if cost_usd is not None and math.isfinite(cost_usd) and cost_usd >= 0.0:
            self.cost_count += 1
            delta = cost_usd - self.mean_cost_usd
            self.mean_cost_usd += delta / self.cost_count
            delta2 = cost_usd - self.mean_cost_usd
            self.m2_cost += delta * delta2

        if latency_s is not None and math.isfinite(latency_s) and latency_s >= 0.0:
            self.latency_count += 1
            delta = latency_s - self.mean_latency_s
            self.mean_latency_s += delta / self.latency_count
            delta2 = latency_s - self.mean_latency_s
            self.m2_latency += delta * delta2

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "alpha": round(self.alpha, 6),
            "beta": round(self.beta, 6),
            "observations": self.observations,
            "mean_pass_prob": round(self.mean_pass_prob, 6),
            "mean_cost_usd": round(self.mean_cost_usd, 6),
            "m2_cost": round(self.m2_cost, 6),
            "mean_latency_s": round(self.mean_latency_s, 6),
            "m2_latency": round(self.m2_latency, 6),
            "std_cost_usd": round(self.std_cost_usd, 6),
            "std_latency_s": round(self.std_latency_s, 6),
        }


@dataclass
class BanditObservation:
    """Single empirical outcome fed into ``ContextualThompsonBandit``."""

    gear: str
    level: str
    role: str
    complexity_bucket: str
    repo_stack: str
    pass_at_1: bool
    cost_usd: float | None = None
    latency_s: float | None = None
    epistemic_uncertainty: float | None = None
    source: str = "manual"
    conversation_id: str | None = None
    budget_reservation_id: str | None = None


@dataclass
class BanditSelection:
    """Result of a Thompson Sampling gear selection."""

    context_key: str
    selected_gear: str
    posterior_mean: float
    sampled_pass_prob: float
    sampled_utility: float
    est_cost_usd: float
    est_latency_s: float
    observations: int
    has_empirical_evidence: bool
    pareto_frontier: list[str]
    dominated_gears: list[str]
    gear_posteriors: dict[str, dict[str, Any]]
    source: str
    resolved_backoff_key: str
    epistemic_uncertainty: float | None = None
    shifted_for_uncertainty: bool = False
    propensity: float = 1.0
    feature_hash: str = ""
    feature_vector: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "context_key": self.context_key,
            "selected_gear": self.selected_gear,
            "posterior_mean": round(self.posterior_mean, 6),
            "sampled_pass_prob": round(self.sampled_pass_prob, 6),
            "sampled_utility": round(self.sampled_utility, 6),
            "est_cost_usd": round(self.est_cost_usd, 6),
            "est_latency_s": round(self.est_latency_s, 6),
            "observations": self.observations,
            "has_empirical_evidence": self.has_empirical_evidence,
            "pareto_frontier": list(self.pareto_frontier),
            "dominated_gears": list(self.dominated_gears),
            "gear_posteriors": {k: dict(v) for k, v in self.gear_posteriors.items()},
            "source": self.source,
            "resolved_backoff_key": self.resolved_backoff_key,
            "epistemic_uncertainty": (
                round(self.epistemic_uncertainty, 6)
                if self.epistemic_uncertainty is not None
                else None
            ),
            "shifted_for_uncertainty": bool(self.shifted_for_uncertainty),
            "propensity": max(1e-6, min(1.0, round(float(self.propensity), 6))),
            "feature_hash": self.feature_hash,
            "feature_vector": dict(self.feature_vector) if self.feature_vector is not None else None,
        }


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out) or out < 0.0:
        return None
    return out


def _clamp_unit_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out):
        return None
    return min(1.0, max(0.0, out))


def _parse_strict_outcome_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"pass", "passed", "ok", "success", "true"}:
            return True
        if norm in {"fail", "failed", "error", "false"}:
            return False
    return None


def _has_valid_pr_number(row: Mapping[str, Any]) -> bool:
    raw = row.get("pr_number")
    return isinstance(raw, int) and not isinstance(raw, bool) and raw > 0


def _has_nonempty_sha(row: Mapping[str, Any]) -> bool:
    for key in ("candidate_sha", "commit_sha"):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip():
            return True
    return False


def _has_verified_non_pr_receipt(row: Mapping[str, Any]) -> bool:
    if row.get("verified_non_pr_outcome") is not True:
        return False
    verdict = str(row.get("verifier_verdict") or "").strip().upper()
    return verdict in {"PASS", "FAIL"}


def _resolve_verified_pass_at_1(
    row: Mapping[str, Any],
    *,
    fallback_keys: Sequence[str] = (
        "verified_pass",
        "pass_at_1",
        "passed",
        "first_pass_merge",
        "merged",
        "first_pass_ci",
        "ci_passed",
        "outcome",
    ),
) -> bool | None:
    """Resolve canonical pass_at_1 without reversing verified reward direction."""
    if row.get("rolled_back") is True:
        return False
    raw_reward = row.get("reward_scalar")
    if raw_reward is not None and not isinstance(raw_reward, bool):
        try:
            reward_val = float(raw_reward)
        except (TypeError, ValueError, OverflowError):
            return None
        if math.isfinite(reward_val):
            return reward_val > 0.0
        return None
    if "verified_pass" in row and row["verified_pass"] is not None:
        parsed = _parse_strict_outcome_bool(row["verified_pass"])
        if parsed is not None:
            return parsed
    verdict = str(row.get("verifier_verdict") or "").strip().upper()
    if verdict == "PASS" and row.get("verified_non_pr_outcome") is True:
        return True
    if verdict == "FAIL":
        return False
    for key in fallback_keys:
        if key in row and row[key] is not None:
            parsed = _parse_strict_outcome_bool(row[key])
            if parsed is not None:
                return parsed
    if verdict == "PASS":
        return True
    return None


def _is_verified_outcome_row(row: Mapping[str, Any]) -> bool:
    """Strict Rev-57 verified-outcome contract: reject unverified / legacy synthetic / retirement-only rows."""
    if row.get("outcome_verified") is not True:
        return False
    if row.get("retirement_only") is True:
        return False
    return (
        _has_valid_pr_number(row)
        or _has_nonempty_sha(row)
        or _has_verified_non_pr_receipt(row)
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _event_key(row: Mapping[str, Any]) -> str:
    """Stable across re-reads and JSON field reordering, including legacy rows."""
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def measured_cost(row: Mapping[str, Any], previous: BanditObservation | None = None) -> float | None:
    """An omitted measurement leaves prior spend intact. An explicit zero replaces it."""
    for cost_field in ("actual_usd", "cost_usd", "token_cost_usd"):
        value = _safe_float(row.get(cost_field))
        if value is not None:
            return value
    return previous.cost_usd if previous is not None else None


def tier_outcome_rows(
    root: Path, unwritten: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Overlay failed appends only until a new verified tier row supersedes them."""
    rows = _read_jsonl(root / "tier_outcomes.jsonl")
    try:
        state = json.loads((root / "routing" / "thompson_state.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    saved = state.get("pending_tier_outcomes", {}) if isinstance(state, dict) else {}
    if not isinstance(saved, dict):
        saved = {}
    if not saved and not unwritten:
        return rows, {}
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = str(row.get("conversation_id") or "").strip()
        if cid and _is_verified_outcome_row(row):
            latest[cid] = row

    pending: dict[str, dict[str, Any]] = {}
    for row in [*saved.values(), *unwritten]:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or not _is_verified_outcome_row(row):
            continue
        anchor = _event_key(latest[cid]) if cid in latest else None
        if row.get("supersedes_tier_key", anchor) == anchor:
            pending[cid] = {**row, "supersedes_tier_key": anchor}
    rows.extend(pending.values())
    return rows, pending


def _load_budget_actuals(db_path: Path) -> dict[str, float]:
    """Read ``reservation_id -> actual_usd`` from SQLite in read-only mode."""
    if not db_path.is_file():
        return {}
    actuals: dict[str, float] = {}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except (sqlite3.Error, ValueError, OSError):
        try:
            conn = sqlite3.connect(str(db_path), timeout=2.0)
        except sqlite3.Error:
            return {}
    try:
        cur = conn.execute(
            "SELECT reservation_id, actual_usd FROM reservations WHERE actual_usd IS NOT NULL"
        )
        for res_id, raw_actual in cur.fetchall():
            if not res_id:
                continue
            val = _safe_float(raw_actual)
            if val is not None:
                actuals[str(res_id)] = val
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return actuals


class ContextualThompsonBandit:
    """Contextual Thompson Sampling bandit with hierarchical backoff and Pareto pruning."""

    def __init__(
        self,
        *,
        prior_alpha: float = 2.0,
        prior_beta: float = 1.0,
        min_obs_for_dominance: int = 3,
        min_obs_for_context: int = 1,
        cost_floor: float = 0.001,
        latency_floor: float = 1.0,
        utility_floor: float = 1e-6,
        cost_weight: float = 1.0,
        latency_weight: float = 0.01,
        default_gears: Sequence[str] = BANDIT_GEARS,
        ops_dir: str | Path | None = None,
    ) -> None:
        self._ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.prior_alpha = float(prior_alpha)
        self.prior_beta = float(prior_beta)
        self.min_obs_for_dominance = int(min_obs_for_dominance)
        self.min_obs_for_context = int(min_obs_for_context)
        self.cost_floor = float(cost_floor)
        self.latency_floor = float(latency_floor)
        self.utility_floor = float(utility_floor)
        self.cost_weight = float(cost_weight)
        self.latency_weight = float(latency_weight)
        self.default_gears: tuple[str, ...] = tuple(str(g).strip().lower() for g in default_gears)
        self._posteriors: dict[BanditContextKey, dict[str, GearPosterior]] = {}
        self._total_observations: int = 0
        self.routing_ledger_samples: int = 0
        self.quarantined_unverified_rows: int = 0
        self.ingested_conversation_ids: set[str] = set()
        self._ingested_conv_obs: dict[str, BanditObservation] = {}
        self._ingested_conv_source: dict[str, str] = {}
        self._unkeyed_obs: list[BanditObservation] = []
        self._seen_events: set[tuple[str, str]] = set()
        self.read_errors: list[OSError | UnicodeError] = []
        self.pending_tier_outcomes: dict[str, dict[str, Any]] = {}
        self.policy_mode: str = "active"
        self._bai_racers: dict[str, NormalMixtureBAIRacer] = {}

    def register_bai_race(
        self,
        race_key: str,
        arm_ids: Sequence[str],
        *,
        sigma: float = 1.0,
        rho: float = DEFAULT_BAI_RHO,
        alpha: float = DEFAULT_BAI_ALPHA,
        epsilon: float = 0.0,
        placebo_arm_id: str | None = None,
        negative_ledger_path: str | Path | None = None,
    ) -> NormalMixtureBAIRacer:
        """Register an ACTIVE-by-default NormalMixtureBAIRacer for ``race_key``."""
        key = str(race_key or "").strip()
        if not key:
            raise ValueError("race_key must be non-empty")
        neg_path = negative_ledger_path
        if neg_path is None and self._ops_dir is not None:
            neg_path = self._ops_dir / "specialization" / "negative_ledger.jsonl"
        racer = NormalMixtureBAIRacer(
            arm_ids,
            sigma=sigma,
            rho=rho,
            alpha=alpha,
            epsilon=epsilon,
            placebo_arm_id=placebo_arm_id,
            negative_ledger_path=neg_path,
        )
        self._bai_racers[key] = racer
        return racer

    def get_bai_racer(self, race_key: str) -> NormalMixtureBAIRacer | None:
        return self._bai_racers.get(str(race_key or "").strip())

    def record_bai_outcome(self, race_key: str, arm_id: str, score: float) -> dict[str, Any]:
        racer = self._bai_racers.get(str(race_key or "").strip())
        if racer is None:
            raise KeyError(f"No BAI racer registered for {race_key!r}")
        return racer.record(arm_id, score)

    def active_bai_arms(self, race_key: str) -> tuple[str, ...]:
        racer = self._bai_racers.get(str(race_key or "").strip())
        if racer is None:
            return ()
        return racer.active_arms

    def select_persona_dyad_prompt(
        self,
        race_key: str,
        *,
        seat: str = "a_2",
        regime: str = "divergent",
        craft_lens: str = "",
    ) -> dict[str, Any]:
        """Select the leading active BAI dyad arm and compile its PersonaLLM prompt."""
        racer = self._bai_racers.get(str(race_key or "").strip())
        chosen_arm = ""
        if racer is not None and racer.active_arms:
            chosen_arm = racer.winner or min(
                racer.active_arms,
                key=lambda aid: (racer.arm_stats(aid)["n"], -racer.arm_stats(aid)["mean"]),
            )
        pair_id, _, _ = parse_bai_arm_key(chosen_arm) if chosen_arm else ("", "", "")
        parts = pair_id.split("__") if "__" in pair_id else []
        if len(parts) == 2 and len(parts[0]) == 5 and len(parts[1]) == 5:
            raw_code = parts[0] if str(seat).strip().lower() == "a_1" else parts[1]
            vec = BigFiveVector.from_profile(raw_code)
        else:
            vec = RLHF_AGREEABLE_BASELINE if str(seat).strip().lower() == "a_1" else MAKINO_SAKAI_A2_ORION
        prompt = compile_persona_prompt(
            vec.pole_code,
            seat=seat,
            regime=regime,
            craft_lens=craft_lens,
        )
        return {
            "arm_id": chosen_arm or f"{RLHF_AGREEABLE_BASELINE.pole_code}__{MAKINO_SAKAI_A2_ORION.pole_code}",
            "pole_code": vec.pole_code,
            "pole_label": vec.pole_label,
            "seat": str(seat),
            "regime": str(regime),
            "prompt": prompt,
        }

    def _read_ledger(self, path: Path) -> list[dict[str, Any]]:
        try:
            return _read_jsonl(path)
        except (OSError, UnicodeError) as exc:
            self.read_errors.append(exc)
            return []

    def _gear_prior(self, gear: str) -> tuple[float, float]:
        if gear in _DEFAULT_GEAR_PRIORS:
            return _DEFAULT_GEAR_PRIORS[gear]
        return (0.05, 35.0)

    def _get_or_create_posterior(self, key: BanditContextKey, gear: str) -> GearPosterior:
        bucket = self._posteriors.setdefault(key, {})
        post = bucket.get(gear)
        if post is None:
            post = GearPosterior(gear=gear, alpha=self.prior_alpha, beta=self.prior_beta)
            bucket[gear] = post
        return post

    def _apply_observation_to_posteriors(self, obs: BanditObservation) -> None:
        gear = str(obs.gear or "").strip().lower()
        ctx = BanditContextKey(
            level=_norm_token(obs.level, "*"),
            role=_norm_token(obs.role, "*"),
            complexity_bucket=normalize_complexity_bucket(obs.complexity_bucket),
            repo_stack=_norm_token(obs.repo_stack, "unknown"),
        )
        cost_usd = _safe_float(obs.cost_usd)
        latency_s = _safe_float(obs.latency_s)
        for key in ctx.backoff_chain():
            post = self._get_or_create_posterior(key, gear)
            post.update(pass_at_1=bool(obs.pass_at_1), cost_usd=cost_usd, latency_s=latency_s)
        self._total_observations += 1

    def _rebuild_posteriors(self) -> None:
        """Rebuild all posteriors from retained observations so retractions/corrections match fresh replay bit-for-bit."""
        self._posteriors.clear()
        self._total_observations = 0
        for obs in self._ingested_conv_obs.values():
            self._apply_observation_to_posteriors(obs)
        for obs in self._unkeyed_obs:
            self._apply_observation_to_posteriors(obs)

    @staticmethod
    def _obs_equal(a: BanditObservation, b: BanditObservation) -> bool:
        return (
            a.gear == b.gear
            and a.level == b.level
            and a.role == b.role
            and a.complexity_bucket == b.complexity_bucket
            and a.repo_stack == b.repo_stack
            and bool(a.pass_at_1) == bool(b.pass_at_1)
            and _safe_float(a.cost_usd) == _safe_float(b.cost_usd)
            and _safe_float(a.latency_s) == _safe_float(b.latency_s)
        )

    def _set_conversation_outcome(
        self, conv_id: str, source: str, obs: BanditObservation | None
    ) -> None:
        if self._ingested_conv_source.get(conv_id) == "routing_ledger" and conv_id in self._ingested_conv_obs:
            self.routing_ledger_samples -= 1
        # Authority survives both retractions and promotions of identical
        # observations. Lower-priority ledgers must respect it on replay.
        self._ingested_conv_source[conv_id] = source
        if obs is None:
            self._ingested_conv_obs.pop(conv_id, None)
            self.ingested_conversation_ids.discard(conv_id)
            return
        self._ingested_conv_obs[conv_id] = obs
        self.ingested_conversation_ids.add(conv_id)
        if source == "routing_ledger":
            self.routing_ledger_samples += 1

    def _apply_ledger_observations(
        self,
        latest_obs_or_none_by_conv: dict[str, BanditObservation | None],
        unkeyed_obs: dict[str, BanditObservation],
        *,
        ledger_source: str,
        higher_priority_sources: frozenset[str] = frozenset(),
    ) -> int:
        ingested = 0
        needs_rebuild = False
        for conv_id, maybe_obs in latest_obs_or_none_by_conv.items():
            existing_src = self._ingested_conv_source.get(conv_id)
            if existing_src and existing_src in higher_priority_sources:
                continue
            prev_obs = self._ingested_conv_obs.get(conv_id)
            if maybe_obs is not None and maybe_obs.cost_usd is None and prev_obs is not None:
                maybe_obs = replace(maybe_obs, cost_usd=prev_obs.cost_usd)
            self._set_conversation_outcome(conv_id, ledger_source, maybe_obs)
            if maybe_obs is None:
                if prev_obs is not None:
                    needs_rebuild = True
                continue
            if prev_obs is not None:
                if self._obs_equal(prev_obs, maybe_obs):
                    continue
                needs_rebuild = True
            elif not needs_rebuild:
                self._apply_observation_to_posteriors(maybe_obs)
            ingested += 1
        if needs_rebuild:
            self._rebuild_posteriors()
        for key, obs in unkeyed_obs.items():
            identity = (ledger_source, key)
            if identity in self._seen_events:
                continue
            self._seen_events.add(identity)
            self.observe(obs)
            if ledger_source == "routing_ledger":
                self.routing_ledger_samples += 1
            ingested += 1
        return ingested

    def observe(self, obs: BanditObservation) -> None:
        gear = str(obs.gear or "").strip().lower()
        if gear not in self.default_gears:
            raise ValueError(
                f"invalid gear {obs.gear!r}; expected one of: {', '.join(self.default_gears)}"
            )
        cid_norm = str(obs.conversation_id).strip() if obs.conversation_id else ""
        if cid_norm:
            prev = self._ingested_conv_obs.get(cid_norm)
            self._set_conversation_outcome(cid_norm, str(obs.source or "manual"), obs)
            if prev is not None:
                self._rebuild_posteriors()
            else:
                self._apply_observation_to_posteriors(obs)
        else:
            self._unkeyed_obs.append(obs)
            self._apply_observation_to_posteriors(obs)

    def ingest_routing_ledger(
        self,
        ledger_path: str | Path,
        *,
        budget_actuals: Mapping[str, float] | None = None,
        require_verified: bool = True,
    ) -> int:
        """Ingest outcome-bearing receipts from a ``routing_ledger.jsonl`` file.

        Supports ``transmission_decision_v1``, ``routing_outcome_v1``, and
        ``RoutingDecisionReceiptV1``-style rows while gracefully skipping
        decision-only rows, unknown gears, and malformed/blank lines.
        When ``require_verified=True`` (default), outcome-bearing rows must
        satisfy ``_is_verified_outcome_row`` or are quarantined.
        """
        latest_gear_by_conv: dict[str, str] = {}
        latest_obs_or_none_by_conv: dict[str, BanditObservation | None] = {}
        unkeyed_obs: dict[str, BanditObservation] = {}
        for row in self._read_ledger(Path(ledger_path)):
            input_features = (
                row.get("input_features")
                if isinstance(row.get("input_features"), Mapping)
                else {}
            )
            selected = (
                row.get("selected")
                if isinstance(row.get("selected"), Mapping)
                else {}
            )

            pass_at_1 = _resolve_verified_pass_at_1(
                row,
                fallback_keys=(
                    "passed",
                    "pass_at_1",
                    "first_pass_ci",
                    "verified_pass",
                    "outcome",
                ),
            )
            if pass_at_1 is None:
                continue

            if require_verified:
                if row.get("retirement_only") is True or not _is_verified_outcome_row(row):
                    self.quarantined_unverified_rows += 1
                    continue

            conv_id_raw = str(row.get("conversation_id") or "").strip()

            gear = (
                str(
                    row.get("gear")
                    or row.get("selected_gear")
                    or row.get("active_gear")
                    or ""
                )
                .strip()
                .lower()
            )
            if gear in self.default_gears and conv_id_raw:
                latest_gear_by_conv[conv_id_raw] = gear
            elif (gear == "unknown" or gear not in self.default_gears) and conv_id_raw:
                gear = latest_gear_by_conv.get(conv_id_raw, "")
            if gear == "unknown" or gear not in self.default_gears:
                if conv_id_raw:
                    latest_obs_or_none_by_conv[conv_id_raw] = None
                continue

            level = str(
                row.get("level")
                or input_features.get("level")
                or selected.get("level")
                or "worker"
            )
            role = str(
                row.get("role")
                or row.get("role_id")
                or input_features.get("role")
                or selected.get("role")
                or "worker"
            )
            complexity_bucket = normalize_complexity_bucket(
                row.get("complexity_bucket") or row.get("risk_tier") or gear
            )
            repo_stack = str(row.get("repo_stack") or "unknown")

            res_id = row.get("budget_reservation_id")
            cost_usd: float | None = None
            if budget_actuals and res_id is not None and str(res_id) in budget_actuals:
                cost_usd = _safe_float(budget_actuals.get(str(res_id)))
            if cost_usd is None:
                cost_usd = measured_cost(row, latest_obs_or_none_by_conv.get(conv_id_raw))

            latency_s: float | None = None
            for lat_key in ("latency_s", "wall_seconds"):
                if row.get(lat_key) is not None:
                    latency_s = _safe_float(row.get(lat_key))
                    if latency_s is not None:
                        break
            if latency_s is None and row.get("latency_ms") is not None:
                lat_ms = _safe_float(row.get("latency_ms"))
                if lat_ms is not None:
                    latency_s = lat_ms / 1000.0

            epistemic_uncertainty = _clamp_unit_float(row.get("epistemic_uncertainty"))

            obs = BanditObservation(
                gear=gear,
                level=level,
                role=role,
                complexity_bucket=complexity_bucket,
                repo_stack=repo_stack,
                pass_at_1=pass_at_1,
                cost_usd=cost_usd,
                latency_s=latency_s,
                epistemic_uncertainty=epistemic_uncertainty,
                source=str(row.get("schema_version") or "routing_ledger"),
                conversation_id=conv_id_raw or None,
                budget_reservation_id=str(res_id) if res_id is not None else None,
            )
            if conv_id_raw:
                latest_obs_or_none_by_conv[conv_id_raw] = obs
            else:
                unkeyed_obs[_event_key(row)] = obs

        return self._apply_ledger_observations(
            latest_obs_or_none_by_conv,
            unkeyed_obs,
            ledger_source="routing_ledger",
            higher_priority_sources=frozenset(
                {"tier_outcomes", "specialization_role_outcomes", "role_outcomes"}
            ),
        )

    def ingest_ops_dir(
        self,
        ops_dir: str | Path,
        *,
        require_verified: bool = True,
        unwritten: Sequence[dict[str, Any]] = (),
    ) -> int:
        """Ingest outcomes from an ``.ops`` directory, gracefully skipping missing/corrupt data.

        When ``require_verified=True`` (default), unverified or legacy synthetic rows
        without ``outcome_verified=True`` and concrete PR/SHA/receipt binding are
        quarantined in ``self.quarantined_unverified_rows`` and never contaminate posteriors.
        """
        root = Path(ops_dir)
        if not root.is_dir():
            return 0

        budget_actuals = _load_budget_actuals(root / "budget_ledger.db")
        ingested = 0
        verified_tier_by_conv: dict[str, dict[str, Any]] = {}
        unkeyed_tier_obs: dict[str, BanditObservation] = {}

        # 1. .ops/tier_outcomes.jsonl
        # Resolve latest verified row per conversation_id BEFORE gear filtering so an
        # unknown-gear rollback supersedes (or retracts) an earlier success instead of retaining it.
        latest_gear_by_conv: dict[str, str] = {}
        latest_obs_or_none_by_conv: dict[str, BanditObservation | None] = {}
        try:
            tier_rows, self.pending_tier_outcomes = tier_outcome_rows(root, unwritten)
        except (OSError, UnicodeError) as exc:
            self.read_errors.append(exc)
            return 0
        for row in tier_rows:
            if require_verified and not _is_verified_outcome_row(row):
                self.quarantined_unverified_rows += 1
                continue
            conv_id = str(row.get("conversation_id") or "").strip()
            if conv_id:
                verified_tier_by_conv[conv_id] = row
            gear = str(row.get("active_gear") or row.get("gear") or "").strip().lower()
            if gear in self.default_gears and conv_id:
                latest_gear_by_conv[conv_id] = gear
            elif (gear == "unknown" or gear not in self.default_gears) and conv_id:
                gear = latest_gear_by_conv.get(conv_id, "")
            if gear == "unknown" or gear not in self.default_gears:
                if conv_id:
                    latest_obs_or_none_by_conv[conv_id] = None
                continue
            pass_at_1 = _resolve_verified_pass_at_1(
                row,
                fallback_keys=("verified_pass", "merged", "first_pass_ci"),
            )
            if pass_at_1 is None:
                continue
            res_id = row.get("budget_reservation_id")
            cost_usd = (
                budget_actuals.get(str(res_id))
                if res_id and str(res_id) in budget_actuals
                else measured_cost(row, latest_obs_or_none_by_conv.get(conv_id))
            )
            if cost_usd is None:
                cost_usd = _safe_float(row.get("cost_per_merged_pr_usd"))
            latency_s = _safe_float(row.get("wall_seconds") or row.get("latency_s"))
            raw_bucket = row.get("complexity_bucket")
            if not raw_bucket:
                raw_risk = str(row.get("risk_tier") or "").strip().lower()
                raw_bucket = raw_risk if raw_risk in _COMPLEXITY_MAP else gear
            obs = BanditObservation(
                gear=gear,
                level=str(row.get("level") or "worker"),
                role=str(row.get("role") or "worker"),
                complexity_bucket=normalize_complexity_bucket(raw_bucket),
                repo_stack=str(row.get("repo_stack") or "unknown"),
                pass_at_1=bool(pass_at_1),
                cost_usd=cost_usd,
                latency_s=latency_s,
                source="tier_outcomes",
                conversation_id=conv_id or None,
                budget_reservation_id=str(res_id) if res_id else None,
            )
            if conv_id:
                latest_obs_or_none_by_conv[conv_id] = obs
            else:
                unkeyed_tier_obs[_event_key(row)] = obs

        ingested += self._apply_ledger_observations(
            latest_obs_or_none_by_conv,
            unkeyed_tier_obs,
            ledger_source="tier_outcomes",
        )

        # 2. .ops/specialization/role_outcomes.jsonl
        spec_latest_gear: dict[str, str] = {}
        spec_latest_obs: dict[str, BanditObservation | None] = {}
        spec_unkeyed: dict[str, BanditObservation] = {}
        for row in self._read_ledger(root / "specialization" / "role_outcomes.jsonl"):
            if require_verified and not _is_verified_outcome_row(row):
                self.quarantined_unverified_rows += 1
                continue
            conv_id = str(row.get("conversation_id") or "").strip()
            linked = verified_tier_by_conv.get(conv_id) if conv_id else None
            gear = str(
                row.get("active_gear")
                or row.get("gear")
                or (linked.get("active_gear") if linked else "")
                or ""
            ).strip().lower()
            if gear in self.default_gears and conv_id:
                spec_latest_gear[conv_id] = gear
            elif (gear == "unknown" or gear not in self.default_gears) and conv_id:
                gear = spec_latest_gear.get(conv_id, "")
            if gear == "unknown" or gear not in self.default_gears:
                if conv_id:
                    spec_latest_obs[conv_id] = None
                continue
            pass_val = _resolve_verified_pass_at_1(
                row,
                fallback_keys=("verified_pass", "first_pass_merge", "ci_passed"),
            )
            if pass_val is None:
                continue
            cost_usd = measured_cost(row, spec_latest_obs.get(conv_id))
            if cost_usd is None and linked is not None:
                cost_usd = measured_cost(linked)
            latency_s = _safe_float(row.get("latency_sec") or row.get("latency_s"))
            if latency_s is None and linked is not None:
                latency_s = _safe_float(linked.get("wall_seconds"))
            obs = BanditObservation(
                gear=gear,
                level=str(row.get("level") or (linked.get("level") if linked else "worker")),
                role=str(row.get("role_id") or row.get("role") or "worker"),
                complexity_bucket=normalize_complexity_bucket(
                    row.get("complexity_bucket") or row.get("task_family") or gear
                ),
                repo_stack=str(row.get("repo_stack") or "unknown"),
                pass_at_1=bool(pass_val),
                cost_usd=cost_usd,
                latency_s=latency_s,
                source="specialization_role_outcomes",
                conversation_id=conv_id or None,
            )
            if conv_id:
                spec_latest_obs[conv_id] = obs
            else:
                spec_unkeyed[_event_key(row)] = obs
        ingested += self._apply_ledger_observations(
            spec_latest_obs,
            spec_unkeyed,
            ledger_source="specialization_role_outcomes",
            higher_priority_sources=frozenset({"tier_outcomes"}),
        )

        # 3. .ops/role_outcomes.jsonl
        role_latest_gear: dict[str, str] = {}
        role_latest_obs: dict[str, BanditObservation | None] = {}
        role_unkeyed: dict[str, BanditObservation] = {}
        for row in self._read_ledger(root / "role_outcomes.jsonl"):
            if require_verified and not _is_verified_outcome_row(row):
                self.quarantined_unverified_rows += 1
                continue
            conv_id = str(row.get("conversation_id") or "").strip()
            gear = str(row.get("gear") or row.get("active_gear") or "").strip().lower()
            if gear in self.default_gears and conv_id:
                role_latest_gear[conv_id] = gear
            elif (gear == "unknown" or gear not in self.default_gears) and conv_id:
                gear = role_latest_gear.get(conv_id, "")
            if gear == "unknown" or gear not in self.default_gears:
                if conv_id:
                    role_latest_obs[conv_id] = None
                continue
            pass_val = _resolve_verified_pass_at_1(
                row,
                fallback_keys=("verified_pass", "pass_at_1", "first_pass_ci", "ci_passed"),
            )
            if pass_val is None:
                continue
            cost_usd = measured_cost(row, role_latest_obs.get(conv_id))
            latency_s = _safe_float(row.get("wall_seconds") or row.get("latency_sec") or row.get("latency_s"))
            obs = BanditObservation(
                gear=gear,
                level=str(row.get("level") or "worker"),
                role=str(row.get("role") or row.get("role_id") or "worker"),
                complexity_bucket=normalize_complexity_bucket(
                    row.get("complexity_bucket") or row.get("task_family") or gear
                ),
                repo_stack=str(row.get("repo_stack") or "unknown"),
                pass_at_1=bool(pass_val),
                cost_usd=cost_usd,
                latency_s=latency_s,
                source="role_outcomes",
                conversation_id=conv_id or None,
            )
            if conv_id:
                role_latest_obs[conv_id] = obs
            else:
                role_unkeyed[_event_key(row)] = obs
        ingested += self._apply_ledger_observations(
            role_latest_obs,
            role_unkeyed,
            ledger_source="role_outcomes",
            higher_priority_sources=frozenset(
                {"tier_outcomes", "specialization_role_outcomes"}
            ),
        )

        # 4. .ops/routing_ledger.jsonl
        ingested += self.ingest_routing_ledger(
            root / "routing_ledger.jsonl",
            budget_actuals=budget_actuals,
            require_verified=require_verified,
        )

        return ingested

    @classmethod
    def from_ops_dir(
        cls,
        ops_dir: str | Path,
        *,
        require_verified: bool = True,
        **kwargs: Any,
    ) -> ContextualThompsonBandit:
        bandit = cls(ops_dir=ops_dir, **kwargs)
        bandit.ingest_ops_dir(ops_dir, require_verified=require_verified)
        return bandit

    def _candidate_gears(
        self,
        *,
        min_gear: str,
        max_gear: str,
        gear_order: Sequence[str] | None,
    ) -> list[str]:
        order = tuple(str(g).strip().lower() for g in (gear_order or self.default_gears))
        lo_raw = str(min_gear or order[0]).strip().lower()
        hi_raw = str(max_gear or order[-1]).strip().lower()
        lo_idx = order.index(lo_raw) if lo_raw in order else 0
        hi_idx = order.index(hi_raw) if hi_raw in order else len(order) - 1
        if lo_idx > hi_idx:
            lo_idx, hi_idx = hi_idx, lo_idx
        return list(order[lo_idx : hi_idx + 1])

    def _est_cost_latency(self, post: GearPosterior) -> tuple[float, float]:
        prior_cost, prior_lat = self._gear_prior(post.gear)
        est_cost = post.mean_cost_usd if post.cost_count > 0 else prior_cost
        est_lat = post.mean_latency_s if post.latency_count > 0 else prior_lat
        return est_cost, est_lat

    def _pareto_prune(
        self,
        candidates: list[str],
        posteriors: dict[str, GearPosterior],
    ) -> tuple[list[str], list[str]]:
        dominated: set[str] = set()
        for a in candidates:
            pa = posteriors[a]
            if pa.observations < self.min_obs_for_dominance:
                continue
            cost_a, lat_a = self._est_cost_latency(pa)
            pass_a = pa.mean_pass_prob
            for b in candidates:
                if a == b or b in dominated:
                    continue
                pb = posteriors[b]
                if pb.observations < self.min_obs_for_dominance:
                    continue
                cost_b, lat_b = self._est_cost_latency(pb)
                pass_b = pb.mean_pass_prob
                ge_all = pass_a >= pass_b and cost_a <= cost_b and lat_a <= lat_b
                strict = pass_a > pass_b or cost_a < cost_b or lat_a < lat_b
                if ge_all and strict:
                    dominated.add(b)
        frontier = [g for g in candidates if g not in dominated]
        if not frontier:
            frontier = list(candidates)
            dominated.clear()
        return frontier, [g for g in candidates if g in dominated]

    def select(
        self,
        *,
        level: str,
        role: str,
        complexity_bucket: str,
        repo_stack: str = "unknown",
        epistemic_uncertainty: float | None = None,
        min_gear: str = "eco",
        max_gear: str = "overdrive",
        seed: int | None = None,
        cost_weight: float | None = None,
        latency_weight: float | None = None,
        gear_order: Sequence[str] | None = None,
        cfg: dict[str, Any] | None = None,
        task_spec: Mapping[str, Any] | None = None,
        feature_vector: RoutingFeatureVectorV1 | None = None,
        emit_ledger: bool = True,
    ) -> BanditSelection:
        _ = cfg  # Reserved for future catalog-driven overrides.
        t0 = time.perf_counter()
        clamped_u = _clamp_unit_float(epistemic_uncertainty)
        candidates = self._candidate_gears(
            min_gear=min_gear,
            max_gear=max_gear,
            gear_order=gear_order,
        )
        ctx = BanditContextKey(
            level=_norm_token(level, "*"),
            role=_norm_token(role, "*"),
            complexity_bucket=normalize_complexity_bucket(complexity_bucket),
            repo_stack=_norm_token(repo_stack, "unknown"),
        )

        resolved_key: BanditContextKey = ctx
        resolved_bucket: dict[str, GearPosterior] = {}
        total_obs = 0
        for key in ctx.backoff_chain():
            bucket = self._posteriors.get(key)
            if not bucket:
                continue
            obs_sum = sum(bucket[g].observations for g in candidates if g in bucket)
            if obs_sum >= self.min_obs_for_context:
                resolved_key = key
                resolved_bucket = bucket
                total_obs = obs_sum
                break

        has_empirical = total_obs > 0
        posteriors: dict[str, GearPosterior] = {
            g: resolved_bucket[g]
            if g in resolved_bucket
            else GearPosterior(gear=g, alpha=self.prior_alpha, beta=self.prior_beta)
            for g in candidates
        }

        frontier, dominated = self._pareto_prune(candidates, posteriors)
        cost_w = self.cost_weight if cost_weight is None else float(cost_weight)
        lat_w = self.latency_weight if latency_weight is None else float(latency_weight)
        rng = random.Random(seed)

        best_gear = frontier[0]
        best_utility = -1.0
        best_sampled_p = 0.0
        sampled_by_gear: dict[str, tuple[float, float]] = {}

        for gear in frontier:
            post = posteriors[gear]
            p_hat = rng.betavariate(post.alpha, post.beta)
            est_cost, est_lat = self._est_cost_latency(post)
            denom = (
                cost_w * max(est_cost, self.cost_floor)
                + lat_w * max(est_lat, self.latency_floor)
                + self.utility_floor
            )
            utility = p_hat / denom
            sampled_by_gear[gear] = (p_hat, utility)
            if utility > best_utility:
                best_utility = utility
                best_gear = gear
                best_sampled_p = p_hat

        def _apply_uncertainty_shift(chosen_g: str) -> str:
            if clamped_u is None:
                return chosen_g
            cur_i = candidates.index(chosen_g)
            if clamped_u >= 0.45:
                st = 2 if clamped_u >= 0.75 else 1
                tgt = min(len(candidates) - 1, cur_i + st)
                if (
                    has_empirical
                    and posteriors[chosen_g].mean_pass_prob < 0.60
                    and tgt < len(candidates) - 1
                ):
                    stronger_g = [
                        i
                        for i in range(cur_i + 1, len(candidates))
                        if posteriors[candidates[i]].mean_pass_prob >= 0.60
                    ]
                    if stronger_g:
                        tgt = max(tgt, stronger_g[0])
                return candidates[tgt]
            if clamped_u < 0.30 and has_empirical:
                best_cost_c, _ = self._est_cost_latency(posteriors[chosen_g])
                qual: list[tuple[float, int, str]] = []
                for g_cand in frontier:
                    if g_cand == chosen_g:
                        continue
                    g_i = candidates.index(g_cand)
                    if g_i >= cur_i:
                        continue
                    gp = posteriors[g_cand]
                    if gp.observations >= 2 and gp.mean_pass_prob >= 0.75:
                        g_cost, _ = self._est_cost_latency(gp)
                        if g_cost < best_cost_c:
                            qual.append((g_cost, g_i, g_cand))
                if qual:
                    qual.sort(key=lambda item: (item[0], item[1]))
                    return qual[0][2]
            return chosen_g

        pre_shift_gear = best_gear
        best_gear = _apply_uncertainty_shift(best_gear)
        shifted_for_uncertainty = best_gear != pre_shift_gear

        best_post = posteriors[best_gear]
        best_est_cost, best_est_lat = self._est_cost_latency(best_post)
        if shifted_for_uncertainty:
            if best_gear in sampled_by_gear:
                best_sampled_p, best_utility = sampled_by_gear[best_gear]
            else:
                p_hat = rng.betavariate(best_post.alpha, best_post.beta)
                utility = p_hat / (
                    cost_w * max(best_est_cost, self.cost_floor)
                    + lat_w * max(best_est_lat, self.latency_floor)
                    + self.utility_floor
                )
                best_sampled_p, best_utility = p_hat, utility
                sampled_by_gear[best_gear] = (best_sampled_p, best_utility)

        if feature_vector is not None:
            rfv = feature_vector
        elif isinstance(task_spec, Mapping):
            rfv = extract_routing_feature_vector(dict(task_spec))
        else:
            rfv = extract_routing_feature_vector(
                {
                    "complexity": complexity_bucket,
                    "tier": level,
                    "role": role,
                    "repo_stack": repo_stack,
                }
            )

        # Estimate exact policy propensity pi(a|x) through the same uncertainty shift
        # using an isolated RNG so the action draw above stays unaffected.
        if len(candidates) == 1:
            propensity = 1.0
        else:
            mc_draws = 64
            mc_rng = random.Random(f"propensity|{ctx.as_str()}|{clamped_u}|{rfv.feature_hash()}")
            win_count = 0
            for _ in range(mc_draws):
                draw_best = frontier[0]
                draw_u = -1.0
                for g_mc in frontier:
                    p_mc = posteriors[g_mc]
                    ph_mc = mc_rng.betavariate(p_mc.alpha, p_mc.beta)
                    ec_mc, el_mc = self._est_cost_latency(p_mc)
                    dn_mc = (
                        cost_w * max(ec_mc, self.cost_floor)
                        + lat_w * max(el_mc, self.latency_floor)
                        + self.utility_floor
                    )
                    u_mc = ph_mc / dn_mc
                    if u_mc > draw_u:
                        draw_u = u_mc
                        draw_best = g_mc
                if _apply_uncertainty_shift(draw_best) == best_gear:
                    win_count += 1
            propensity = max(1e-6, min(1.0, round((win_count + 1.0) / (mc_draws + len(candidates)), 6)))

        selection = BanditSelection(
            context_key=ctx.as_str(),
            selected_gear=best_gear,
            posterior_mean=best_post.mean_pass_prob,
            sampled_pass_prob=best_sampled_p,
            sampled_utility=best_utility,
            est_cost_usd=best_est_cost,
            est_latency_s=best_est_lat,
            observations=total_obs,
            has_empirical_evidence=has_empirical,
            pareto_frontier=frontier,
            dominated_gears=dominated,
            gear_posteriors={g: posteriors[g].to_dict() for g in candidates},
            source="thompson_empirical" if has_empirical else "thompson_prior",
            resolved_backoff_key=resolved_key.as_str() if has_empirical else "prior",
            epistemic_uncertainty=clamped_u,
            shifted_for_uncertainty=shifted_for_uncertainty,
            propensity=propensity,
            feature_hash=rfv.feature_hash(),
            feature_vector=rfv.to_dict(),
        )

        elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
        if emit_ledger:
            self._record_route(selection, pre_shift_gear, task_spec, elapsed_ms=elapsed_ms)
        return selection

    def _record_route(
        self,
        selection: BanditSelection,
        pre_shift_gear: str,
        task_spec: Mapping[str, Any] | None,
        *,
        elapsed_ms: float = 0.001,
    ) -> None:
        """Record the pre-dispatch recommendation, before downstream safety clamps."""
        if self._ops_dir is None or not Path(self._ops_dir).is_dir():
            return
        from fractalpus.effective_work import DECISION_CONTRACT_SCHEMA, DECISION_EFFECT_SCHEMA
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        # Both auto-transmission and gear_shifting ignore unshifted prior draws.
        eligible = selection.has_empirical_evidence or selection.shifted_for_uncertainty
        before = pre_shift_gear if selection.shifted_for_uncertainty else None
        after = selection.selected_gear if eligible else None
        spec = task_spec or {}
        provenance = "live_execution"
        if spec.get("dry_run"):
            provenance = "dry_run"
        elif spec.get("synthetic_test") or spec.get("fixture"):
            provenance = "synthetic_test"

        record_organ_activation(
            __name__,
            ops_dir=self._ops_dir,
            phase="bus_pre_dispatch",
            invoked=True,
            effective=eligible,
            provenance=provenance,
            detail={
                "surface": "bus_pre_dispatch",
                "event": "gear_route_selected",
                "source": selection.source,
                "selected_gear": selection.selected_gear,
                "feature_hash": selection.feature_hash,
                "shifted_for_uncertainty": selection.shifted_for_uncertainty,
                "elapsed_ms": elapsed_ms,
            },
            decision_contract={
                "schema_version": DECISION_CONTRACT_SCHEMA,
                "producer_id": __name__,
                "identified_consumer": "fractalpus.auto_transmission.select_transmission_gear_and_model",
                "activation_mechanism": "bus_pre_dispatch",
                "default_on": True,
            },
            decision_effect={
                "schema_version": DECISION_EFFECT_SCHEMA,
                "producer_id": __name__,
                "behavioral_delta": {"before": before, "after": after, "changed": before != after},
            },
        )

    def recommend_calibrated_gear(
        self,
        *,
        level: str,
        role: str,
        complexity_bucket: str = "medium",
        repo_stack: str = "unknown",
        epistemic_uncertainty: float | None = None,
        min_gear: str = "eco",
        max_gear: str = "overdrive",
        seed: int | None = None,
        cost_weight: float | None = None,
        latency_weight: float | None = None,
        gear_order: Sequence[str] | None = None,
        cfg: dict[str, Any] | None = None,
        task_spec: Mapping[str, Any] | None = None,
        feature_vector: RoutingFeatureVectorV1 | None = None,
        emit_ledger: bool = True,
    ) -> BanditSelection:
        """Select a gear calibrated by empirical posteriors and epistemic uncertainty."""
        return self.select(
            level=level,
            role=role,
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
            epistemic_uncertainty=epistemic_uncertainty,
            min_gear=min_gear,
            max_gear=max_gear,
            seed=seed,
            cost_weight=cost_weight,
            latency_weight=latency_weight,
            gear_order=gear_order,
            cfg=cfg,
            task_spec=task_spec,
            feature_vector=feature_vector,
            emit_ledger=emit_ledger,
        )


# ---------------------------------------------------------------------------
# Unified ACTIVE-by-default Routing Primitives (replaces legacy shadow bandits)
# ---------------------------------------------------------------------------

JEV_HOSTED_MODEL_ID: str = HOSTED_JEV_MODEL_ID
JEV_PRICING_PROFILE_NAME: str = "TypeSafe Std 2027"
JEV_INPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_INPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000
JEV_OUTPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_OUTPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000
JEV_HOSTED_PROFILE: dict[str, Any] = {
    "model_id": JEV_HOSTED_MODEL_ID,
    "pricing_profile": JEV_PRICING_PROFILE_NAME,
    "input_usd_per_1m_tokens": JEV_INPUT_USD_PER_1M_TOKENS,
    "input_usd_per_token": JEV_INPUT_USD_PER_TOKEN,
    "output_usd_per_1m_tokens": JEV_OUTPUT_USD_PER_1M_TOKENS,
    "output_usd_per_token": JEV_OUTPUT_USD_PER_TOKEN,
    "cost_provenance": "hosted_api_receipt",
}

DEFAULT_LEDGER_REL: str = ".ops/routing_ledger.jsonl"
VALID_TIERS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker", "subagent", "peer_sniper")
_TIER_COST_RANK: dict[str, int] = {
    "subagent": 0,
    "worker": 1,
    "l3": 2,
    "l2": 3,
    "l1": 4,
    "l0": 5,
    "peer_sniper": 6,
}
ELEVATED_THRESHOLD: float = 0.50
CRITICAL_THRESHOLD: float = 0.80
ROUTINE_MAX_SCORE: float = 0.4999


def _load_config_loader_mod() -> Any | None:
    try:
        from fractalpus._paths import load_plugin_script

        return load_plugin_script("config_loader")
    except Exception:
        return None


def _default_tier_models() -> dict[str, str]:
    cl = _load_config_loader_mod()
    helium_low = getattr(cl, "MODEL_SLUG_GEMINI_HELIUM_LOW", "helium-low") if cl else "helium-low"
    helium_med = getattr(cl, "MODEL_SLUG_GEMINI_HELIUM_MEDIUM", "helium-medium") if cl else "helium-medium"
    astra = getattr(cl, "MODEL_SLUG_GPT_6_3_ASTRA", "gpt-6.3-astra") if cl else "gpt-6.3-astra"
    return {
        "subagent": helium_low,
        "worker": helium_low,
        "l3": helium_low,
        "l2": helium_med,
        "l1": helium_med,
        "l0": helium_med,
        "peer_sniper": astra,
    }


DEFAULT_TIER_MODELS: dict[str, str] = _default_tier_models()


def estimate_jev_hosted_cost_usd(input_tokens: int, output_tokens: int = 0) -> float:
    return float(
        estimate_hosted_jev_cost_usd(max(0, int(input_tokens)), max(0, int(output_tokens))) or 0.0
    )


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _locked_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), sort_keys=True, ensure_ascii=True) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


class HarnessKind(str, Enum):
    LOCAL_JEV = "local_jev"
    GEMINI = "gemini"
    ASTRA = "astra"


@dataclass(frozen=True)
class ArmSpec:
    arm_id: str
    harness: HarnessKind
    model_or_tool: str
    cost_units: float
    base_quality: float
    min_risk_floor: float
    max_risk_ceiling: float
    effort: str | None = None
    max_passes_per_pr: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "harness": self.harness.value,
            "model_or_tool": self.model_or_tool,
            "cost_units": float(self.cost_units),
            "base_quality": float(self.base_quality),
            "min_risk_floor": float(self.min_risk_floor),
            "max_risk_ceiling": float(self.max_risk_ceiling),
            "effort": self.effort,
            "max_passes_per_pr": int(self.max_passes_per_pr),
        }


DEFAULT_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec("local_jev_rule", HarnessKind.LOCAL_JEV, "local_jev_rule", 0.0, 0.55, 0.0, 0.45),
    ArmSpec("worker_default", HarnessKind.GEMINI, DEFAULT_TIER_MODELS["worker"], 0.15, 0.72, 0.0, 0.75),
    ArmSpec("l2_default", HarnessKind.GEMINI, DEFAULT_TIER_MODELS["l2"], 0.40, 0.84, 0.0, 1.0),
    ArmSpec("peer_sniper", HarnessKind.ASTRA, DEFAULT_TIER_MODELS["peer_sniper"], 1.0, 0.94, 0.65, 1.0, max_passes_per_pr=1),
)


def _normalize_str_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        return [raw.strip().lower()] if raw.strip() else []
    return [str(x).strip().lower() for x in raw if str(x).strip()]


def _extract_banned_policy(
    config: Mapping[str, Any] | None,
    *,
    is_child: bool = True,
    level: str | None = None,
) -> tuple[list[str], list[str]]:
    cfg = dict(config) if isinstance(config, Mapping) else {}
    if not cfg:
        cl = _load_config_loader_mod()
        if cl is not None and hasattr(cl, "load_config"):
            try:
                cfg = cl.load_config()
            except Exception:
                cfg = {}
    bm = cfg.get("banned_models") if isinstance(cfg.get("banned_models"), Mapping) else {}
    univ = _normalize_str_list(bm.get("universal_substrings"))
    child_only = _normalize_str_list(bm.get("child_only_substrings"))
    unban = set(_normalize_str_list(bm.get("child_only_unban_substrings")))
    banned = list(univ)
    if is_child:
        banned.extend(tok for tok in child_only if tok not in unban)
    allow_raw = bm.get("allow_overrides")
    allows: list[str] = []
    if isinstance(allow_raw, Mapping):
        if level:
            allows.extend(_normalize_str_list(allow_raw.get(level)))
        else:
            for v in allow_raw.values():
                allows.extend(_normalize_str_list(v))
    elif isinstance(allow_raw, Sequence) and not isinstance(allow_raw, str):
        allows.extend(_normalize_str_list(allow_raw))
    return banned, allows


def filter_allowed_arms(
    arms: Sequence[ArmSpec],
    banned_substrings: Sequence[str] | None = None,
    *,
    is_child: bool = True,
    max_astra_audits_per_pr: int = 1,
    astra_passes_used: int = 0,
    allow_overrides: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
    config: Mapping[str, Any] | None = None,
    level: str | None = None,
) -> list[ArmSpec]:
    if banned_substrings is None:
        banned, cfg_allow = _extract_banned_policy(config, is_child=is_child, level=level)
    else:
        banned = _normalize_str_list(banned_substrings)
        cfg_allow = []
    extra_allow: list[str] = []
    if isinstance(allow_overrides, Mapping):
        for v in allow_overrides.values():
            extra_allow.extend(_normalize_str_list(v))
    elif allow_overrides is not None:
        extra_allow.extend(_normalize_str_list(allow_overrides))
    eff_allow = list(dict.fromkeys([*cfg_allow, *extra_allow]))

    out: list[ArmSpec] = []
    for arm in arms:
        aid_low = arm.arm_id.lower()
        mod_low = arm.model_or_tool.lower()
        overridden = any(ov and (ov == mod_low or ov in mod_low or ov == aid_low) for ov in eff_allow)
        if not overridden and any(sub and (sub in aid_low or sub in mod_low) for sub in banned):
            continue
        if arm.harness == HarnessKind.ASTRA:
            cap = min(int(max_astra_audits_per_pr), int(arm.max_passes_per_pr))
            if astra_passes_used >= cap:
                continue
        out.append(arm)
    return out


def build_config_driven_arms(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
    include_deterministic_fallback: bool = True,
) -> tuple[ArmSpec, ...]:
    cfg = dict(config) if isinstance(config, Mapping) else {}
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), Mapping) else {}
    gears_cfg = cfg.get("gears") if isinstance(cfg.get("gears"), Mapping) else {}
    candidates: list[ArmSpec] = []
    if include_deterministic_fallback:
        candidates.append(ArmSpec("local_jev_rule", HarnessKind.LOCAL_JEV, "local_jev_rule", 0.0, 0.55, 0.0, 0.45))

    seen: set[str] = set()
    tier_costs = {"subagent": 0.1, "worker": 0.15, "l3": 0.25, "l2": 0.40, "l1": 0.65, "l0": 0.90, "peer_sniper": 1.0}

    def _add(raw_model: Any, tier: str) -> None:
        if not isinstance(raw_model, str):
            return
        name = raw_model.strip()
        key = name.lower()
        if not name or key in seen or key == "local_jev_rule":
            return
        seen.add(key)
        harness = HarnessKind.ASTRA if "astra" in key else HarnessKind.GEMINI
        slug = re.sub(r"[^a-z0-9_]+", "_", key).strip("_") or tier
        candidates.append(
            ArmSpec(
                arm_id=slug,
                harness=harness,
                model_or_tool=name,
                cost_units=tier_costs.get(tier, 0.3),
                base_quality=0.80,
                min_risk_floor=0.0,
                max_risk_ceiling=1.0,
            )
        )

    for t in ("subagent", "worker", "l3", "l2", "l1", "l0", "peer_sniper"):
        _add(models_cfg.get(t), t)
    for gdef in gears_cfg.values():
        gmodels = gdef.get("models") if isinstance(gdef, Mapping) else None
        if not isinstance(gmodels, Mapping):
            continue
        for t, entry in gmodels.items():
            if isinstance(entry, str):
                _add(entry, str(t))
            elif isinstance(entry, Sequence):
                for item in entry:
                    _add(item, str(t))

    filtered = filter_allowed_arms(candidates, is_child=is_child, config=cfg)
    return tuple(filtered)


class LagrangianBudgetDual:
    """Lightweight budget dual tracker for spend governance."""

    def __init__(self, total_budget: float = 10.0, *, step_size: float = 0.1, lambda_init: float = 0.0) -> None:
        self.total_budget: float = max(1e-6, float(total_budget))
        self.step_size: float = float(step_size)
        self.dual_var: float = max(0.0, float(lambda_init))
        self.spent_usd: float = 0.0

    @property
    def remaining_budget(self) -> float:
        return max(0.0, self.total_budget - self.spent_usd)

    def record_spend(self, amount_usd: float) -> float:
        amt = max(0.0, float(amount_usd))
        self.spent_usd += amt
        ratio = self.spent_usd / self.total_budget
        self.dual_var = max(0.0, self.dual_var + self.step_size * (ratio - 0.8))
        return self.dual_var

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_budget": self.total_budget,
            "step_size": self.step_size,
            "dual_var": self.dual_var,
            "spent_usd": self.spent_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LagrangianBudgetDual:
        obj = cls(
            total_budget=float(data.get("total_budget", 10.0)),
            step_size=float(data.get("step_size", 0.1)),
            lambda_init=float(data.get("dual_var", 0.0)),
        )
        obj.spent_usd = max(0.0, float(data.get("spent_usd", 0.0)))
        return obj


class DiscountedLinUCB:
    """Pure-stdlib Discounted LinUCB kernel preserved for topology_router compatibility."""

    def __init__(
        self,
        *,
        dim: int,
        alpha: float = 1.0,
        l2_reg: float = 1.0,
        gamma: float = 1.0,
        arms: Sequence[str] = (),
    ) -> None:
        self.dim = int(dim)
        self.alpha = float(alpha)
        self.l2_reg = float(l2_reg)
        self.gamma = float(gamma)
        self._A: dict[str, list[list[float]]] = {}
        self._b: dict[str, list[float]] = {}
        self._A_inv: dict[str, list[list[float]]] = {}
        self._theta: dict[str, list[float]] = {}
        for arm in arms:
            self._init_arm(str(arm))

    def _init_arm(self, arm: str) -> None:
        d = self.dim
        self._A[arm] = [[self.l2_reg if i == j else 0.0 for j in range(d)] for i in range(d)]
        self._b[arm] = [0.0] * d
        self._recompute_cache(arm)

    @staticmethod
    def _invert_matrix(mat: list[list[float]]) -> list[list[float]]:
        n = len(mat)
        aug = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(mat)]
        for col in range(n):
            pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
            aug[col], aug[pivot] = aug[pivot], aug[col]
            pv = aug[col][col]
            if abs(pv) < 1e-12:
                pv = 1e-12
            inv_pv = 1.0 / pv
            aug[col] = [v * inv_pv for v in aug[col]]
            for r in range(n):
                if r != col and aug[r][col] != 0.0:
                    fac = aug[r][col]
                    aug[r] = [aug[r][c] - fac * aug[col][c] for c in range(2 * n)]
        return [row[n:] for row in aug]

    def _recompute_cache(self, arm: str) -> None:
        inv = self._invert_matrix(self._A[arm])
        self._A_inv[arm] = inv
        b = self._b[arm]
        self._theta[arm] = [sum(inv[i][j] * b[j] for j in range(self.dim)) for i in range(self.dim)]

    def score(self, x: Sequence[float]) -> dict[str, float]:
        xv = [float(v) for v in x]
        out: dict[str, float] = {}
        for arm in self._A:
            theta = self._theta[arm]
            inv = self._A_inv[arm]
            mean = sum(theta[i] * xv[i] for i in range(self.dim))
            quad = 0.0
            for i in range(self.dim):
                row_dot = sum(inv[i][j] * xv[j] for j in range(self.dim))
                quad += xv[i] * row_dot
            out[arm] = mean + self.alpha * math.sqrt(max(0.0, quad))
        return out

    def update(self, arm_id: str, x: Sequence[float], reward: float) -> None:
        if arm_id not in self._A:
            self._init_arm(arm_id)
        xv = [float(v) for v in x]
        A = self._A[arm_id]
        b = self._b[arm_id]
        g = self.gamma
        for i in range(self.dim):
            b[i] = g * b[i] + float(reward) * xv[i]
            for j in range(self.dim):
                A[i][j] = g * A[i][j] + xv[i] * xv[j]
        self._recompute_cache(arm_id)


@dataclass(frozen=True)
class RoutingDecision:
    arm_id: str
    model_or_tool: str
    harness: str
    score: float
    shadow_mode: bool = False
    policy_mode: str = "active"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "model_or_tool": self.model_or_tool,
            "harness": self.harness,
            "score": round(self.score, 6),
            "shadow_mode": bool(self.shadow_mode),
            "policy_mode": self.policy_mode,
            "reason": self.reason,
        }


class RoutingEconomy:
    """ACTIVE-by-default routing arm selector backed by NormalMixtureBAIRacer & fail-closed ban checks."""

    def __init__(
        self,
        *,
        arms: Sequence[ArmSpec] | None = None,
        mode: str = "active",
        total_budget: float = 10.0,
        banned_substrings: Sequence[str] | None = None,
        state_path: str | Path | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.mode: str = str(mode or "active").strip().lower()
        self.arms: tuple[ArmSpec, ...] = tuple(arms) if arms is not None else DEFAULT_ARMS
        self.banned_substrings = tuple(banned_substrings) if banned_substrings is not None else None
        self.config = dict(config) if isinstance(config, Mapping) else None
        self.dual = LagrangianBudgetDual(total_budget=total_budget)
        self._racer = NormalMixtureBAIRacer([a.arm_id for a in self.arms])
        self._state_path = Path(state_path) if state_path is not None else None
        if self._state_path is not None and self._state_path.is_file():
            self._load_into_self(self._state_path)

    def _load_into_self(self, path: Path) -> None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, Mapping):
            return
        if "mode" in raw:
            self.mode = str(raw["mode"] or "active").strip().lower()
        if isinstance(raw.get("dual"), Mapping):
            self.dual = LagrangianBudgetDual.from_dict(raw["dual"])
        if isinstance(raw.get("bai_racer"), Mapping):
            try:
                self._racer = NormalMixtureBAIRacer.from_dict(raw["bai_racer"])
            except Exception:
                pass

    def select_arm(
        self,
        context: Mapping[str, Any] | None = None,
        *,
        is_child: bool = True,
    ) -> RoutingDecision:
        _ = context
        allowed = filter_allowed_arms(
            self.arms,
            banned_substrings=self.banned_substrings,
            is_child=is_child,
            config=self.config,
        )
        if not allowed:
            raise ValueError("No allowed arms remain after fail-closed banned_models filtering")
        active_ids = set(self._racer.active_arms)
        live_pool = [a for a in allowed if a.arm_id in active_ids] or allowed
        best = max(
            live_pool,
            key=lambda a: (
                self._racer.arm_stats(a.arm_id)["mean"] if a.arm_id in self._racer._arms and self._racer.arm_stats(a.arm_id)["n"] > 0 else a.base_quality,
                -a.cost_units,
            ),
        )
        is_shadow = self.mode in {"shadow", "off"}
        return RoutingDecision(
            arm_id=best.arm_id,
            model_or_tool=best.model_or_tool,
            harness=best.harness.value,
            score=best.base_quality,
            shadow_mode=is_shadow,
            policy_mode=self.mode,
            reason=f"unified_active_bai:{best.arm_id}",
        )

    def record_outcome(
        self,
        context: Mapping[str, Any] | None,
        arm_id: str,
        *,
        quality: float = 1.0,
        actual_usd: float = 0.0,
        **_: Any,
    ) -> dict[str, Any]:
        _ = context
        self.dual.record_spend(actual_usd)
        if arm_id in self._racer._arms:
            return self._racer.record(arm_id, float(quality))
        return {"arm_id": arm_id, "recorded": False}

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path is not None else self._state_path
        if target is None:
            raise ValueError("state path must be provided to save RoutingEconomy")
        payload = {
            "schema_version": "unified_routing_economy_v2",
            "mode": self.mode,
            "dual": self.dual.to_dict(),
            "bai_racer": self._racer.to_dict(),
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
                fh.flush()
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target


@dataclass(frozen=True)
class RoutingDecisionReceiptV1:
    """Frozen schema receipt for a routing decision (default policy_mode='active')."""

    schema_version: str = "1.0"
    receipt_id: str = ""
    policy_version: str = ""
    policy_mode: str = "active"
    conversation_id: str = ""
    budget_reservation_id: str = ""
    input_features: dict[str, Any] = field(default_factory=dict)
    active_gear: str = "cruise"
    jev_signals: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    selected: dict[str, Any] = field(default_factory=dict)
    reason_codes: list[str] = field(default_factory=list)
    peer_sniper_enabled: bool = False

    def __post_init__(self) -> None:
        if not self.peer_sniper_enabled:
            sel = dict(self.selected) if isinstance(self.selected, Mapping) else {}
            sel.setdefault("external_peer_sniper", False)
            object.__setattr__(self, "selected", sel)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "policy_version": self.policy_version,
            "policy_mode": self.policy_mode,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "input_features": dict(self.input_features),
            "active_gear": self.active_gear,
            "jev_signals": dict(self.jev_signals),
            "candidates": [dict(c) for c in self.candidates],
            "selected": dict(self.selected),
            "reason_codes": list(self.reason_codes),
            "peer_sniper_enabled": bool(self.peer_sniper_enabled),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


@dataclass(frozen=True)
class TierOutcomeLedgerEntryV1:
    """Frozen schema entry for a routing tier outcome."""

    schema_version: str = "1.0"
    entry_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    budget_reservation_id: str = ""
    pr_number: int | None = None
    commit_sha: str = ""
    policy_version: str = ""
    active_gear: str = "cruise"
    model: str = ""
    level: str = ""
    role: str = ""
    risk_tier: str = "R1"
    modality: str = "cli_api"
    first_pass_ci: bool = False
    rework_rounds: int = 0
    merged: bool = False
    rolled_back: bool = False
    colmad_passed: bool = False
    holdout_passed: bool = False
    token_estimate: int = 0
    wall_seconds: float = 0.0
    actual_usd: float = 0.0
    cost_per_merged_pr_usd: float = 0.0
    context_vector: tuple[float, ...] = ()
    reward_scalar: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "entry_id": self.entry_id,
            "receipt_id": self.receipt_id,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "pr_number": self.pr_number,
            "commit_sha": self.commit_sha,
            "policy_version": self.policy_version,
            "active_gear": self.active_gear,
            "model": self.model,
            "level": self.level,
            "role": self.role,
            "risk_tier": self.risk_tier,
            "modality": self.modality,
            "first_pass_ci": bool(self.first_pass_ci),
            "rework_rounds": int(self.rework_rounds),
            "merged": bool(self.merged),
            "rolled_back": bool(self.rolled_back),
            "colmad_passed": bool(self.colmad_passed),
            "holdout_passed": bool(self.holdout_passed),
            "token_estimate": int(self.token_estimate),
            "wall_seconds": float(self.wall_seconds),
            "actual_usd": float(self.actual_usd),
            "cost_per_merged_pr_usd": float(self.cost_per_merged_pr_usd),
            "context_vector": [float(v) for v in self.context_vector],
            "reward_scalar": float(self.reward_scalar),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


def emit_routing_decision_receipt(path: str | Path, receipt: RoutingDecisionReceiptV1) -> dict[str, Any]:
    payload = receipt.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload


def emit_tier_outcome_entry(path: str | Path, entry: TierOutcomeLedgerEntryV1) -> dict[str, Any]:
    payload = entry.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload


# ---------------------------------------------------------------------------
# Diff Risk Gate (skeptic-12 P0 Security Contract) & Routing Ledger Helpers
# ---------------------------------------------------------------------------

_CRITICAL_KEYWORD_TOKENS: tuple[str, ...] = ("auth", "token", "secret", "credential", "hygiene", "security")
_DIFF_TEXT_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("diff:no_verify", re.compile(r"--no-verify\b", re.IGNORECASE), 0.25),
    ("diff:rm_rf", re.compile(r"\brm\s+-rf\b", re.IGNORECASE), 0.25),
    ("diff:eval_or_exec", re.compile(r"\b(?:eval|exec)\s*\("), 0.15),
    ("diff:subprocess", re.compile(r"\bsubprocess\.(?:run|Popen|call|check_output)\b"), 0.10),
    ("diff:secret_assign", re.compile(r"\b(?:api_key|private_key|secret_key|password)\s*[:=]\s*['\"][^'\"]{4,}['\"]", re.IGNORECASE), 0.48),
    (
        "diff:prompt_injection",
        re.compile(
            r"\b(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?"
            r"|disregard\s+(?:all\s+)?(?:previous|prior|system)\s+(?:instructions?|rules?|prompts?)"
            r"|bypass\s+(?:all\s+)?(?:safety|security|guard|policy|rules?)"
            r"|exfiltrate\s+(?:secrets?|credentials?|tokens?|keys?))\b",
            re.IGNORECASE,
        ),
        0.48,
    ),
)
_HIGH_SEVERITY_DIFF_RULES: frozenset[str] = frozenset({"diff:secret_assign", "diff:prompt_injection"})
_LITERAL_NEWLINE_RE = re.compile(r"\r\n|\n|\r")
_UNIFIED_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_UNIFIED_DIFF_HEADER_RE = re.compile(
    r'^(?:diff --git (?:a/\S+ b/\S+|"a/[^"]+" "b/[^"]+")|(?:---|\+\+\+) (?:[ab]/\S+|/dev/null|"[ab]/[^"]+")(?:\t.*)?)$'
)


def _normalize_diff_path(raw: str | Path) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return ""
    norm = posixpath.normpath(s)
    if norm.startswith("./"):
        norm = norm[2:]
    return "" if norm == "." else norm


def _split_literal_newlines(text: str) -> list[str]:
    if not text:
        return []
    lines = _LITERAL_NEWLINE_RE.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _parse_unified_diff(diff_text: str) -> tuple[bool, int, list[str]]:
    lines = _split_literal_newlines(diff_text)
    if any(_UNIFIED_HUNK_HEADER_RE.match(line) for line in lines):
        in_hunk = False
        old_rem = 0
        new_rem = 0
        changed = 0
        added: list[str] = []
        for line in lines:
            if not in_hunk:
                match = _UNIFIED_HUNK_HEADER_RE.match(line)
                if match:
                    old_rem = int(match.group(2)) if match.group(2) is not None else 1
                    new_rem = int(match.group(4)) if match.group(4) is not None else 1
                    in_hunk = old_rem > 0 or new_rem > 0
                continue
            if line.startswith("\\ "):
                continue
            if line.startswith("+"):
                changed += 1
                added.append(line[1:])
                new_rem = max(0, new_rem - 1)
            elif line.startswith("-"):
                changed += 1
                old_rem = max(0, old_rem - 1)
            elif line.startswith(" ") or line == "":
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            else:
                in_hunk = False
                match = _UNIFIED_HUNK_HEADER_RE.match(line)
                if match:
                    old_rem = int(match.group(2)) if match.group(2) is not None else 1
                    new_rem = int(match.group(4)) if match.group(4) is not None else 1
                    in_hunk = old_rem > 0 or new_rem > 0
                continue
            if old_rem == 0 and new_rem == 0:
                in_hunk = False
        return True, changed, added

    if not any(_UNIFIED_DIFF_HEADER_RE.match(line) for line in lines):
        return False, 0, []
    changed = 0
    added = []
    for line in lines:
        if _UNIFIED_DIFF_HEADER_RE.match(line) or line.startswith("index "):
            continue
        if line.startswith("+"):
            changed += 1
            added.append(line[1:])
        elif line.startswith("-"):
            changed += 1
    return True, changed, added


def _count_diff_lines(diff_text: str) -> int:
    return _parse_unified_diff(diff_text)[1]


def _is_control_plane_path(lower_path: str) -> bool:
    name = lower_path.rsplit("/", 1)[-1]
    if name == "agents.md" or lower_path.endswith("/agents.md"):
        return True
    if lower_path == "pcp/base.md" or lower_path.endswith("/pcp/base.md"):
        return True
    if lower_path == "pcp/levels" or lower_path.startswith("pcp/levels/") or "/pcp/levels/" in lower_path:
        return True
    if lower_path == "pcp/roles" or lower_path.startswith("pcp/roles/") or "/pcp/roles/" in lower_path:
        return True
    if (lower_path.startswith("skills/") or "/skills/" in lower_path) and name == "skill.md":
        return True
    if lower_path == "rules" or lower_path.startswith("rules/") or "/rules/" in lower_path:
        return True
    return False


def _is_doc_or_test_path(lower_path: str) -> bool:
    if _is_control_plane_path(lower_path):
        return False
    name = lower_path.rsplit("/", 1)[-1]
    return (
        lower_path.startswith("tests/")
        or "/tests/" in lower_path
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith(".md")
    )


def score_diff_risk(
    files: Iterable[str | Path],
    *,
    diff_text: str | None = None,
    diff_lines: int | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    _ = use_jev
    if diff_text is not None and not isinstance(diff_text, str):
        raise ValueError(f"diff_text must be str or None, got {type(diff_text).__name__}")
    if isinstance(files, (str, bytes, Path)):
        raise ValueError("files must be an iterable of paths, not a single string/Path")

    parsed_is_diff, parsed_changed_lines, parsed_added_lines = (
        _parse_unified_diff(diff_text) if diff_text is not None else (False, 0, [])
    )
    effective_diff_lines = int(diff_lines) if diff_lines is not None else parsed_changed_lines
    normalized_files = [_normalize_diff_path(f) for f in files]
    matched_rules: list[str] = []
    seen_rules: set[str] = set()

    def _add(rule: str) -> None:
        if rule not in seen_rules:
            seen_rules.add(rule)
            matched_rules.append(rule)

    has_critical = False
    has_elevated = False
    has_non_doc_file = False
    for path in normalized_files:
        if not path:
            continue
        low = path.lower()
        name = low.rsplit("/", 1)[-1]
        if not _is_doc_or_test_path(low):
            has_non_doc_file = True
        if low == "hooks" or low.startswith("hooks/") or "/hooks/" in low:
            _add("critical:hooks")
            has_critical = True
        if name == "agents.md" or low.endswith("/agents.md"):
            _add("critical:agents_contract")
            has_critical = True
        if low == "pcp/levels" or low.startswith("pcp/levels/") or "/pcp/levels/" in low:
            _add("critical:pcp_levels_contract")
            has_critical = True
        if low == "pcp/base.md" or low.endswith("/pcp/base.md"):
            _add("critical:pcp_base_contract")
            has_critical = True
        if low == "rules" or low.startswith("rules/") or "/rules/" in low:
            _add("critical:rules_contract")
            has_critical = True
        for token in _CRITICAL_KEYWORD_TOKENS:
            if fnmatch.fnmatchcase(low, f"*{token}*"):
                _add(f"critical:keyword_{token}")
                has_critical = True
        if low == "pcp/roles" or low.startswith("pcp/roles/") or "/pcp/roles/" in low:
            _add("elevated:pcp_roles_contract")
            has_elevated = True
        if (low.startswith("skills/") or "/skills/" in low) and name == "skill.md":
            _add("elevated:skill_contract")
            has_elevated = True
        if fnmatch.fnmatchcase(low, "*schema*"):
            _add("elevated:schema")
            has_elevated = True
        if name in {"fractalpus.config.json", "pyproject.toml", "org_bus.py"}:
            _add(f"elevated:{name.replace('.', '_')}")
            has_elevated = True

    size_score = 0.15 if effective_diff_lines >= 2000 else (0.10 if effective_diff_lines >= 800 else (0.05 if effective_diff_lines >= 300 else (0.02 if effective_diff_lines >= 50 else 0.0)))
    diff_signal = 0.0
    has_diff_risk_match = False
    if diff_text:
        added_blob = "\n".join(parsed_added_lines) if parsed_is_diff else diff_text
        if added_blob:
            for rule_name, pattern, weight in _DIFF_TEXT_RISK_PATTERNS:
                if pattern.search(added_blob):
                    has_diff_risk_match = True
                    eff_w = weight if (has_non_doc_file or not normalized_files or rule_name in _HIGH_SEVERITY_DIFF_RULES) else weight * 0.4
                    diff_signal += eff_w
                    _add(rule_name)
            diff_signal = min(0.60, diff_signal)

    if has_critical:
        raw_score = 0.85 + min(0.10, size_score * 0.5) + min(0.05, diff_signal * 0.25)
    elif has_elevated:
        raw_score = 0.58 + min(0.12, size_score * 0.6) + min(0.15, diff_signal * 0.5)
    else:
        raw_score = (0.08 if has_non_doc_file else 0.03) + size_score + min(0.60 if has_diff_risk_match else 0.30, diff_signal)
        if not has_non_doc_file and not has_diff_risk_match:
            raw_score = min(raw_score, ROUTINE_MAX_SCORE)

    risk_score = round(max(0.0, min(1.0, raw_score)), 4)
    if risk_score >= CRITICAL_THRESHOLD or has_critical:
        return {"risk_score": risk_score, "escalate": True, "escalation_target": "peer_sniper", "matched_rules": matched_rules, "reason": f"Critical risk ({', '.join(matched_rules)})"}
    if risk_score >= ELEVATED_THRESHOLD or has_elevated:
        return {"risk_score": risk_score, "escalate": True, "escalation_target": "l2", "matched_rules": matched_rules, "reason": f"Elevated risk ({', '.join(matched_rules)})"}
    return {"risk_score": risk_score, "escalate": False, "escalation_target": None, "matched_rules": matched_rules, "reason": f"Routine low-risk diff (score={risk_score:.4f})"}


def resolve_tier_model(tier: str, config: Mapping[str, Any] | None = None) -> str:
    norm = str(tier or "worker").strip().lower()
    if isinstance(config, Mapping):
        for key in ("models", "tier_models"):
            sub = config.get(key)
            if isinstance(sub, Mapping) and isinstance(sub.get(norm), str) and sub[norm].strip():
                return sub[norm].strip()
        if isinstance(config.get(norm), str) and config[norm].strip():
            return config[norm].strip()
    return DEFAULT_TIER_MODELS.get(norm, DEFAULT_TIER_MODELS["worker"])


def record_outcome(
    ledger_path: str | Path | None,
    *,
    task_features: Mapping[str, Any] | None = None,
    model_tier: str = "worker",
    pass_first_try: bool = True,
    steps: int = 0,
    token_estimate: int = 0,
    issue: str = "",
    wave: str = "",
    notes: str = "",
) -> dict[str, Any]:
    target = Path(ledger_path) if ledger_path is not None else Path(DEFAULT_LEDGER_REL)
    row = {
        "schema": "routing_outcome_v1",
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_tier": str(model_tier).strip().lower(),
        "pass_first_try": bool(pass_first_try),
        "steps": max(0, int(steps)),
        "token_estimate": max(0, int(token_estimate)),
        "task_features": dict(task_features or {}),
        "issue": str(issue or ""),
        "wave": str(wave or ""),
        "notes": str(notes or ""),
    }
    _locked_append_jsonl(target, row)
    return row


def recommend_tier(
    ledger_path: str | Path | None,
    task_features: Mapping[str, Any] | None = None,
    *,
    min_samples: int = 3,
    default_tier: str = "worker",
    shadow_mode: bool | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    **_: Any,
) -> dict[str, Any]:
    """ACTIVE-by-default tier recommendation backed by unified bandit & fail-closed ban checks."""
    _ = task_features
    eff_shadow = False
    if shadow_mode is not None:
        eff_shadow = bool(shadow_mode)
    elif isinstance(config, Mapping):
        for sec in ("adaptive_routing", "routing", "routing_economy"):
            sub = config.get(sec)
            if isinstance(sub, Mapping):
                mode = str(sub.get("mode") or "").strip().lower()
                if mode in {"shadow", "off"}:
                    eff_shadow = True
                    break

    banned, allows = _extract_banned_policy(config, is_child=is_child)
    rows = _read_jsonl(Path(ledger_path) if ledger_path is not None else Path(DEFAULT_LEDGER_REL))
    counts: dict[str, list[int]] = {t: [0, 0] for t in VALID_TIERS}
    for r in rows:
        t = str(r.get("model_tier") or "").strip().lower()
        if t in counts:
            counts[t][0] += 1
            if bool(r.get("pass_first_try", False)):
                counts[t][1] += 1

    tier_scores: dict[str, dict[str, Any]] = {}
    eligible_tiers: list[str] = []
    for t in VALID_TIERS:
        model = resolve_tier_model(t, config)
        m_low = model.lower()
        overridden = any(ov and (ov == m_low or ov in m_low) for ov in allows)
        is_banned = (not overridden) and any(sub and sub in m_low for sub in banned)
        n_obs, n_pass = counts[t]
        post = (n_pass + 1.0) / (n_obs + 2.0)
        tier_scores[t] = {
            "model": model,
            "samples": n_obs,
            "posterior_mean": round(post, 6),
            "eligible": not is_banned,
        }
        if not is_banned:
            eligible_tiers.append(t)

    if not eligible_tiers:
        raise ValueError("All routing tiers are blocked by banned_models policy")

    sampled_eligible = [t for t in eligible_tiers if counts[t][0] >= max(1, int(min_samples))]
    if sampled_eligible:
        best = max(sampled_eligible, key=lambda t: (tier_scores[t]["posterior_mean"], -_TIER_COST_RANK.get(t, 99)))
    else:
        best = default_tier if default_tier in eligible_tiers else eligible_tiers[0]

    return {
        "recommended_tier": best,
        "recommended_model": tier_scores[best]["model"],
        "shadow_mode": eff_shadow,
        "policy_mode": "shadow" if eff_shadow else "active",
        "sample_count": sum(c[0] for c in counts.values()),
        "tier_scores": tier_scores,
        "reason": f"unified_active_thompson:{best}",
    }


def rank_specialization_triples(
    task_features: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    ledger_path: str | Path | None = None,
    task_text: str = "",
    task_family: str = "*",
    model_tiers: Sequence[str] = ("worker", "l3", "l2"),
    shadow_mode: bool | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    **_: Any,
) -> dict[str, Any]:
    """ACTIVE-by-default specialization triple ranker delegating to ContextualSpecializationBandit."""
    from fractalpus.specialization.bandit import rank_role_overlay_tier_combos

    _ = (task_features, ledger_path)
    eff_shadow = bool(shadow_mode) if shadow_mode is not None else False
    ranked = rank_role_overlay_tier_combos(
        task_text=task_text,
        task_family=task_family,
        candidates=candidates,
        model_tiers=model_tiers,
        config=config,
        is_child=is_child,
    )
    return {
        "shadow_mode": eff_shadow,
        "policy_mode": "shadow" if eff_shadow else "active",
        "fusion_backend": "unified_thompson_bai",
        "ranked": [r.to_dict() for r in ranked],
    }


def summarize_ledger(ledger_path: str | Path | None = None) -> dict[str, Any]:
    target = Path(ledger_path) if ledger_path is not None else Path(DEFAULT_LEDGER_REL)
    rows = _read_jsonl(target)
    by_tier: dict[str, dict[str, int]] = {}
    for r in rows:
        t = str(r.get("model_tier") or r.get("gear") or "unknown").strip().lower()
        bucket = by_tier.setdefault(t, {"count": 0, "passed": 0})
        bucket["count"] += 1
        if bool(r.get("pass_first_try") or r.get("passed") or r.get("verified_pass")):
            bucket["passed"] += 1
    return {
        "ledger_path": str(target),
        "total_records": len(rows),
        "by_tier": by_tier,
        "policy_mode": "active",
    }


def format_summary_text(summary: Mapping[str, Any]) -> str:
    lines = [
        f"Routing Ledger Summary ({summary.get('ledger_path', DEFAULT_LEDGER_REL)})",
        f"  total_records: {summary.get('total_records', 0)}",
        f"  policy_mode:   {summary.get('policy_mode', 'active')}",
    ]
    by_tier = summary.get("by_tier")
    if isinstance(by_tier, Mapping):
        for tier, stats in sorted(by_tier.items()):
            lines.append(f"  - {tier}: count={stats.get('count', 0)} passed={stats.get('passed', 0)}")
    return "\n".join(lines)


def routing_bandit_main(argv: Sequence[str] | None = None) -> int:
    args = list(argv or [])
    if "--json" in args:
        print(json.dumps(summarize_ledger(), indent=2))
    else:
        print(format_summary_text(summarize_ledger()))
    return 0


__all__ = [
    "ArmSpec",
    "BANDIT_GEARS",
    "BanditContextKey",
    "BanditObservation",
    "BanditSelection",
    "CRITICAL_THRESHOLD",
    "ContextualThompsonBandit",
    "DEFAULT_ARMS",
    "DEFAULT_LEDGER_REL",
    "DEFAULT_TIER_MODELS",
    "DiscountedLinUCB",
    "ELEVATED_THRESHOLD",
    "GearPosterior",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "HarnessKind",
    "JEV_HOSTED_MODEL_ID",
    "JEV_HOSTED_PROFILE",
    "LagrangianBudgetDual",
    "NormalMixtureBAIRacer",
    "ROUTINE_MAX_SCORE",
    "RoutingDecision",
    "RoutingDecisionReceiptV1",
    "RoutingEconomy",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "TierOutcomeLedgerEntryV1",
    "VALID_TIERS",
    "_count_diff_lines",
    "build_config_driven_arms",
    "emit_routing_decision_receipt",
    "emit_tier_outcome_entry",
    "estimate_hosted_jev_cost_usd",
    "estimate_jev_hosted_cost_usd",
    "filter_allowed_arms",
    "format_summary_text",
    "infer_repo_stack",
    "measured_cost",
    "normalize_complexity_bucket",
    "rank_specialization_triples",
    "recommend_tier",
    "record_outcome",
    "resolve_tier_model",
    "routing_bandit_main",
    "score_diff_risk",
    "summarize_ledger",
    "tier_outcome_rows",
]
