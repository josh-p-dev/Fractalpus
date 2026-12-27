"""Contextual Thompson Sampling bandit for Fractalpus gear routing.

Pure Python 3.10+ stdlib implementation with:
- Hierarchical backoff over ``(level, role, complexity_bucket, repo_stack)``.
- Beta(alpha, beta) pass@1 posteriors and Welford online cost/latency tracking.
- Pareto dominance pruning over candidate gears with sufficient observations.
- Ingestion from ``.ops/budget_ledger.db``, ``.ops/tier_outcomes.jsonl``,
  ``.ops/specialization/role_outcomes.jsonl``, and ``.ops/role_outcomes.jsonl``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import hashlib
import json
import math
from pathlib import Path
import random
import sqlite3
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.jev_features import (
    RoutingFeatureVectorV1,
    extract_routing_feature_vector,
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
    for field in ("actual_usd", "cost_usd", "token_cost_usd"):
        value = _safe_float(row.get(field))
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


__all__ = [
    "BANDIT_GEARS",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "BanditContextKey",
    "BanditObservation",
    "BanditSelection",
    "ContextualThompsonBandit",
    "GearPosterior",
    "estimate_hosted_jev_cost_usd",
    "infer_repo_stack",
    "normalize_complexity_bucket",
]
