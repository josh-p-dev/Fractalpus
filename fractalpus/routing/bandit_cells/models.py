"""Data models, priors, and context-key helpers for the Thompson bandit."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
