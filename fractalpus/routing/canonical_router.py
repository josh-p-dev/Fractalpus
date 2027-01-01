"""Unified canonical S0 / S1 / S2 router composing arbitrage, bandit, and credit.

Layered architecture:
- **S0 (`S0SubstrateLayer`)**: Deterministic substrate/capacity discovery
  (headroom, circuit state, marginal pricing, 429/Retry-After signals).
- **S1 (`S1SemanticAdvisorLayer`)**: Semantic task-to-substrate scoring
  (hosted ``jev-1.16.0`` S1 or OpenRouter ``:floor`` S2 advisor protocol).
- **S2 (`S2BanditCreditLayer`)**: Contextual Thompson Sampling gear selection
  and SS-31 intervention-aware credit updates.

All existing imports from ``fractalpus.routing.*`` remain 100% compatible.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus._paths import load_plugin_script
from fractalpus.routing._model_slugs import MODEL_SLUG_JEV_1_16_0

_config_loader = load_plugin_script("config_loader")


def assert_model_not_banned(
    model: str | None,
    *,
    cfg: Mapping[str, Any] | None = None,
    context: str = "",
) -> None:
    """Raise ``ValueError`` fail-closed if *model* matches the canonical ban policy."""
    slug = str(model or "").strip()
    if not slug:
        return
    banned, matched = _config_loader.is_model_banned(
        slug,
        cfg=dict(cfg) if cfg is not None else None,
    )
    if banned:
        suffix = f" ({context})" if context else ""
        raise ValueError(
            f"model {slug!r} is banned by canonical policy (matched {matched!r}){suffix}"
        )
from fractalpus.routing.intervention_credit import (
    WarningTrustState,
    apply_intervention_credit_to_bandit,
)
from fractalpus.routing.smartscript_tier_router import (
    SmartScriptTaskSpec,
    SmartScriptTierReceipt,
    SmartScriptTierRouter,
    TierAvailabilitySignal,
)
from fractalpus.routing.subscription_arbitrage import (
    ArbitrageDecision,
    ArbitrageOutcome,
    ArbitrageTaskSignal,
    SemanticRouteAdvisor,
    SubscriptionArbitrageRouter,
    SubstrateCapacitySignal,
)
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    BanditSelection,
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
    ParetoPosteriorSnapshot,
    normalize_complexity_bucket,
)

logger = logging.getLogger(__name__)

PROMPT_CACHE_SCHEMA_VERSION: str = "1.0"
MODEL_SLUG_DEEPSEEK_FLOOR: str = str(
    getattr(_config_loader, "MODEL_SLUG_DEEPSEEK_FLOOR", "deepseek/deepseek-v4.1-flash-1214:floor")
)


@dataclass(frozen=True)
class DistilledPromptCacheEntry:
    """Content-addressed SHA-256 distilled prompt cache entry."""

    cache_key: str
    model_slug: str
    system_prompt_hash: str
    user_prompt_hash: str
    schema_version: str
    payload: dict[str, Any]
    hits: int = 0
    created_utc: str = ""


@dataclass(frozen=True)
class PromptCacheStats:
    """Telemetry summary for ``DistilledPromptCache``."""

    hits: int
    misses: int
    stores: int
    entries: int
    hit_rate: float


class DistilledPromptCache:
    """Content-addressed SHA-256 prompt cache with optional atomic JSON persistence."""

    def __init__(
        self,
        *,
        cache_path: str | Path | None = None,
        schema_version: str = PROMPT_CACHE_SCHEMA_VERSION,
    ) -> None:
        self.cache_path: Path | None = Path(cache_path) if cache_path is not None else None
        self.schema_version: str = str(schema_version).strip() or PROMPT_CACHE_SCHEMA_VERSION
        self._entries: dict[str, DistilledPromptCacheEntry] = {}
        self._hits: int = 0
        self._misses: int = 0
        self._stores: int = 0
        if self.cache_path is not None and self.cache_path.is_file():
            self._load_from_disk()

    @staticmethod
    def hash_text(text: str) -> str:
        """Return the SHA-256 hex digest of UTF-8 *text*."""
        return hashlib.sha256(str(text).encode("utf-8")).hexdigest()

    @staticmethod
    def compute_cache_key(
        *,
        model_slug: str,
        system_prompt: str,
        user_prompt: str,
        schema_version: str = PROMPT_CACHE_SCHEMA_VERSION,
    ) -> tuple[str, str, str]:
        """Compute ``(cache_key, system_prompt_hash, user_prompt_hash)`` via canonical JSON."""
        sys_h = DistilledPromptCache.hash_text(system_prompt)
        usr_h = DistilledPromptCache.hash_text(user_prompt)
        canonical = json.dumps(
            {
                "model_slug": str(model_slug).strip(),
                "schema_version": str(schema_version).strip(),
                "system_prompt_hash": sys_h,
                "user_prompt_hash": usr_h,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        cache_key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return cache_key, sys_h, usr_h

    def get(
        self,
        *,
        model_slug: str,
        system_prompt: str,
        user_prompt: str,
    ) -> DistilledPromptCacheEntry | None:
        """Look up an entry by content-addressed key, updating hit/miss counters."""
        cache_key, _, _ = self.compute_cache_key(
            model_slug=model_slug,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_version=self.schema_version,
        )
        entry = self._entries.get(cache_key)
        if entry is None:
            self._misses += 1
            return None
        self._hits += 1
        updated = DistilledPromptCacheEntry(
            cache_key=entry.cache_key,
            model_slug=entry.model_slug,
            system_prompt_hash=entry.system_prompt_hash,
            user_prompt_hash=entry.user_prompt_hash,
            schema_version=entry.schema_version,
            payload=dict(entry.payload),
            hits=entry.hits + 1,
            created_utc=entry.created_utc,
        )
        self._entries[cache_key] = updated
        return updated

    def put(
        self,
        *,
        model_slug: str,
        system_prompt: str,
        user_prompt: str,
        payload: Mapping[str, Any],
    ) -> DistilledPromptCacheEntry:
        """Store *payload* under its content-addressed key and persist if configured."""
        assert_model_not_banned(model_slug, context="DistilledPromptCache.put")
        cache_key, sys_h, usr_h = self.compute_cache_key(
            model_slug=model_slug,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_version=self.schema_version,
        )
        entry = DistilledPromptCacheEntry(
            cache_key=cache_key,
            model_slug=str(model_slug).strip(),
            system_prompt_hash=sys_h,
            user_prompt_hash=usr_h,
            schema_version=self.schema_version,
            payload=dict(payload),
            hits=0,
            created_utc=datetime.now(timezone.utc).isoformat(),
        )
        self._entries[cache_key] = entry
        self._stores += 1
        if self.cache_path is not None:
            self._save_to_disk()
        return entry

    def stats(self) -> PromptCacheStats:
        """Return cache hit/miss/store statistics."""
        total = self._hits + self._misses
        hit_rate = (self._hits / total) if total > 0 else 0.0
        return PromptCacheStats(
            hits=self._hits,
            misses=self._misses,
            stores=self._stores,
            entries=len(self._entries),
            hit_rate=hit_rate,
        )

    def _load_from_disk(self) -> None:
        if self.cache_path is None:
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed to load prompt cache from %s", self.cache_path, exc_info=True)
            return
        if not isinstance(raw, Mapping):
            return
        entries_raw = raw.get("entries")
        if not isinstance(entries_raw, Mapping):
            return
        for key, item in entries_raw.items():
            if not isinstance(item, Mapping):
                continue
            if str(item.get("schema_version") or "").strip() != self.schema_version:
                continue
            payload = item.get("payload")
            if not isinstance(payload, Mapping):
                continue
            cache_key = str(item.get("cache_key") or key).strip()
            if not cache_key:
                continue
            self._entries[cache_key] = DistilledPromptCacheEntry(
                cache_key=cache_key,
                model_slug=str(item.get("model_slug") or "").strip(),
                system_prompt_hash=str(item.get("system_prompt_hash") or "").strip(),
                user_prompt_hash=str(item.get("user_prompt_hash") or "").strip(),
                schema_version=self.schema_version,
                payload=dict(payload),
                hits=int(item.get("hits") or 0),
                created_utc=str(item.get("created_utc") or ""),
            )

    def _save_to_disk(self) -> None:
        if self.cache_path is None:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = {
            "schema_version": self.schema_version,
            "entries": {
                key: {
                    "cache_key": entry.cache_key,
                    "model_slug": entry.model_slug,
                    "system_prompt_hash": entry.system_prompt_hash,
                    "user_prompt_hash": entry.user_prompt_hash,
                    "schema_version": entry.schema_version,
                    "payload": entry.payload,
                    "hits": entry.hits,
                    "created_utc": entry.created_utc,
                }
                for key, entry in self._entries.items()
            },
        }
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.cache_path.parent),
                prefix=f".{self.cache_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                json.dump(serialized, tmp_file, sort_keys=True, indent=2)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.cache_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


@runtime_checkable
class S0SubstrateLayer(Protocol):
    """S0 deterministic substrate capacity assessment protocol."""

    def assess_capacities(
        self,
        env: Mapping[str, str] | None = None,
    ) -> list[SubstrateCapacitySignal]:
        """Return observed substrate capacity signals."""
        ...


@runtime_checkable
class S1SemanticAdvisorLayer(Protocol):
    """S1 semantic advisor protocol scoring substrates for a task."""

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float] | None:
        """Return optional per-substrate semantic utility scores."""
        ...


@runtime_checkable
class S2BanditCreditLayer(Protocol):
    """S2 bandit gear selection and intervention credit protocol."""

    def select_gear(
        self,
        *,
        level: str,
        role: str,
        complexity_bucket: str,
        repo_stack: str = "unknown",
        **kwargs: Any,
    ) -> BanditSelection:
        """Select a calibrated gear via contextual Thompson sampling."""
        ...

    def observe(self, obs: BanditObservation) -> None:
        """Record an empirical outcome observation."""
        ...

    def apply_intervention_credit(
        self,
        records: Iterable[Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Apply SS-31 intervention-aware credit adjustments."""
        ...


class DefaultS0SubstrateLayer:
    """Default S0 layer delegating to ``SubscriptionArbitrageRouter.build_default_capacities``."""

    def assess_capacities(
        self,
        env: Mapping[str, str] | None = None,
    ) -> list[SubstrateCapacitySignal]:
        return SubscriptionArbitrageRouter.build_default_capacities(env=env)


@dataclass(frozen=True)
class CanonicalRouteRequest:
    """Structured routing request flowing through S0 -> S1 -> S2."""

    task: ArbitrageTaskSignal
    capacities: Sequence[SubstrateCapacitySignal] | None = None
    level: str = "L2"
    role: str | None = None
    advisor: SemanticRouteAdvisor | None = None


@dataclass(frozen=True)
class CanonicalRouteResult:
    """Unified routing decision with per-layer engagement receipts."""

    decision: ArbitrageDecision
    bandit_selection: BanditSelection | None
    s0_capacity_count: int
    s1_advisor_used: bool
    s2_gear: str | None
    layers_engaged: tuple[str, ...]
    pareto_posteriors: tuple[ParetoPosteriorSnapshot, ...] = ()
    prompt_cache_hit: bool = False
    prompt_cache_key: str | None = None


class _CachingSemanticAdvisorAdapter:
    """Lightweight prompt-cache adapter wrapping an S1/S2 semantic advisor."""

    def __init__(
        self,
        advisor: SemanticRouteAdvisor,
        prompt_cache: DistilledPromptCache,
    ) -> None:
        self._advisor = advisor
        self._prompt_cache = prompt_cache
        self.model_slug: str = str(
            getattr(advisor, "model_slug", MODEL_SLUG_JEV_1_16_0) or MODEL_SLUG_JEV_1_16_0
        )
        assert_model_not_banned(self.model_slug, context="_CachingSemanticAdvisorAdapter")
        self.prompt_cache_hit: bool = False
        self.prompt_cache_key: str | None = None

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float] | None:
        system_prompt = "canonical_router.s1_s2_semantic_advisor"
        user_prompt = json.dumps(
            {
                "task": {
                    "task_id": getattr(task, "task_id", ""),
                    "semantic_class": getattr(task, "semantic_class", ""),
                    "complexity_bucket": getattr(task, "complexity_bucket", ""),
                    "repo_stack": getattr(task, "repo_stack", ""),
                    "estimated_input_tokens": getattr(task, "estimated_input_tokens", 0),
                    "estimated_output_tokens": getattr(task, "estimated_output_tokens", 0),
                    "requires_high_reasoning": getattr(task, "requires_high_reasoning", False),
                    "latency_sensitive": getattr(task, "latency_sensitive", False),
                },
                "capacities": [
                    {
                        "substrate_id": getattr(cap, "substrate_id", ""),
                        "headroom": getattr(cap, "headroom", None),
                    }
                    for cap in capacities
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        cached = self._prompt_cache.get(
            model_slug=self.model_slug,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )
        if cached is not None:
            self.prompt_cache_hit = True
            self.prompt_cache_key = cached.cache_key
            scores = cached.payload.get("scores")
            if isinstance(scores, Mapping):
                return {str(k): float(v) for k, v in scores.items()}
            return None

        self.prompt_cache_hit = False
        cache_key, _, _ = self._prompt_cache.compute_cache_key(
            model_slug=self.model_slug,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_version=self._prompt_cache.schema_version,
        )
        self.prompt_cache_key = cache_key

        scores = self._advisor.score_substrates(task, capacities)
        if isinstance(scores, Mapping):
            normalized_scores = {str(k): float(v) for k, v in scores.items()}
            stored = self._prompt_cache.put(
                model_slug=self.model_slug,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                payload={"scores": normalized_scores},
            )
            self.prompt_cache_key = stored.cache_key
            return normalized_scores
        return scores


class CanonicalRouter:
    """Canonical router composing S0 capacity, S1 semantic advisor, and S2 bandit/credit."""

    def __init__(
        self,
        *,
        arbitrage_router: SubscriptionArbitrageRouter | None = None,
        bandit: ContextualThompsonBandit | None = None,
        s0_layer: S0SubstrateLayer | None = None,
        s1_advisor: SemanticRouteAdvisor | None = None,
        trust_store: dict[str, WarningTrustState] | None = None,
        prompt_cache: DistilledPromptCache | None = None,
        smartscript_tier_router: SmartScriptTierRouter | None = None,
    ) -> None:
        self.bandit: ContextualThompsonBandit = bandit or ContextualThompsonBandit()
        self.arbitrage_router: SubscriptionArbitrageRouter = (
            arbitrage_router
            if arbitrage_router is not None
            else SubscriptionArbitrageRouter(bandit=self.bandit)
        )
        self.s0_layer: S0SubstrateLayer = s0_layer or DefaultS0SubstrateLayer()
        self.s1_advisor: SemanticRouteAdvisor | None = s1_advisor
        self._trust_store: dict[str, WarningTrustState] | None = trust_store
        self.prompt_cache: DistilledPromptCache = prompt_cache or DistilledPromptCache()
        self.smartscript_tier_router: SmartScriptTierRouter = (
            smartscript_tier_router or SmartScriptTierRouter()
        )
        self._route_counts: dict[str, int] = {
            "total": 0,
            "s0": 0,
            "s1": 0,
            "s2": 0,
            "fallback": 0,
        }

    def routing_metrics(self) -> dict[str, Any]:
        """Return live Triad S0/S1/S2 engagement and fallback ratio metrics."""
        total = self._route_counts["total"]
        fallback = self._route_counts["fallback"]
        return {
            **self._route_counts,
            "fallback_ratio": (fallback / total) if total > 0 else 0.0,
        }

    def route(self, request: CanonicalRouteRequest) -> CanonicalRouteResult:
        """Route *request* sequentially through S0 -> S1 -> S2."""
        layers: list[str] = ["S0"]

        if request.capacities is not None:
            capacities = list(request.capacities)
        else:
            capacities = list(self.s0_layer.assess_capacities())

        active_advisor = request.advisor if request.advisor is not None else self.s1_advisor
        caching_adapter: _CachingSemanticAdvisorAdapter | None = None
        advisor_for_route: SemanticRouteAdvisor | None = None
        if active_advisor is not None:
            caching_adapter = _CachingSemanticAdvisorAdapter(active_advisor, self.prompt_cache)
            advisor_for_route = caching_adapter

        decision = self.arbitrage_router.route(
            request.task,
            capacities,
            advisor=advisor_for_route,
        )
        for attr in ("model_id", "model", "selected_model"):
            candidate = getattr(decision, attr, None)
            if isinstance(candidate, str) and candidate.strip():
                assert_model_not_banned(candidate, context=f"CanonicalRouter.route.{attr}")
        s1_advisor_used = decision.intelligence_source == "semantic_advisor"
        if s1_advisor_used:
            layers.append("S1")

        self._route_counts["total"] += 1
        self._route_counts["s0"] += 1
        if s1_advisor_used:
            self._route_counts["s1"] += 1
        elif active_advisor is not None:
            self._route_counts["fallback"] += 1
        self._route_counts["s2"] += 1

        role = (
            str(request.role).strip()
            if request.role is not None and str(request.role).strip()
            else str(request.task.semantic_class or "general_engineering")
        )
        level = str(request.level or "L2")
        complexity_bucket = normalize_complexity_bucket(request.task.complexity_bucket)
        repo_stack = str(request.task.repo_stack or "unknown")
        bandit_selection = self.bandit.select(
            level=level,
            role=role,
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
        )
        pareto_posteriors = self.bandit.pareto_posterior_snapshot(
            level=level,
            role=role,
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
        )
        layers.append("S2")

        return CanonicalRouteResult(
            decision=decision,
            bandit_selection=bandit_selection,
            s0_capacity_count=len(capacities),
            s1_advisor_used=s1_advisor_used,
            s2_gear=bandit_selection.selected_gear if bandit_selection is not None else None,
            layers_engaged=tuple(layers),
            pareto_posteriors=pareto_posteriors,
            prompt_cache_hit=(
                caching_adapter.prompt_cache_hit if caching_adapter is not None else False
            ),
            prompt_cache_key=(
                caching_adapter.prompt_cache_key if caching_adapter is not None else None
            ),
        )

    def record_outcome(
        self,
        result: CanonicalRouteResult,
        outcome: ArbitrageOutcome,
    ) -> None:
        """Record execution outcome through the composed arbitrage router."""
        self.arbitrage_router.record_outcome(result.decision, outcome)

    def ingest_empirical_receipt(
        self,
        receipt: EmpiricalOutcomeReceipt | Mapping[str, Any],
    ) -> bool:
        """Ingest a single empirical outcome receipt into ``self.bandit``."""
        return self.bandit.ingest_empirical_receipt(receipt)

    def ingest_empirical_receipts(
        self,
        receipts: Iterable[EmpiricalOutcomeReceipt | Mapping[str, Any]],
    ) -> dict[str, int]:
        """Ingest an iterable of empirical outcome receipts into ``self.bandit``."""
        return self.bandit.ingest_empirical_receipts(receipts)

    def pareto_posteriors(
        self,
        *,
        level: str = "L2",
        role: str = "builder",
        complexity_bucket: str = "medium",
        repo_stack: str = "unknown",
    ) -> tuple[ParetoPosteriorSnapshot, ...]:
        """Return Pareto posterior snapshots from ``self.bandit`` for the given context."""
        return self.bandit.pareto_posterior_snapshot(
            level=level,
            role=role,
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
        )

    def prompt_cache_stats(self) -> PromptCacheStats:
        """Return statistics for ``self.prompt_cache``."""
        return self.prompt_cache.stats()

    def route_smartscript_tier(
        self,
        task: SmartScriptTaskSpec,
        *,
        signals: Mapping[str, TierAvailabilitySignal] | None = None,
        s1_confidence: float | None = None,
        s2_confidence: float | None = None,
    ) -> SmartScriptTierReceipt:
        """Route a SmartScript task tier via ``self.smartscript_tier_router``."""
        return self.smartscript_tier_router.select_tier(
            task,
            signals=signals,
            s1_confidence=s1_confidence,
            s2_confidence=s2_confidence,
        )

    def apply_intervention_credit(
        self,
        records: Iterable[Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Apply SS-31 intervention-aware credit directly to ``self.bandit``."""
        if "trust_store" not in kwargs and self._trust_store is not None:
            kwargs["trust_store"] = self._trust_store
        return apply_intervention_credit_to_bandit(self.bandit, records, **kwargs)


def build_default_router(
    *,
    bandit: ContextualThompsonBandit | None = None,
    s0_layer: S0SubstrateLayer | None = None,
    s1_advisor: SemanticRouteAdvisor | None = None,
    trust_store: dict[str, WarningTrustState] | None = None,
    prompt_cache: DistilledPromptCache | None = None,
) -> CanonicalRouter:
    """Construct a default ``CanonicalRouter`` with unified S0/S1/S2 wiring."""
    resolved_bandit = bandit or ContextualThompsonBandit()
    arbitrage_router = SubscriptionArbitrageRouter(bandit=resolved_bandit)
    return CanonicalRouter(
        arbitrage_router=arbitrage_router,
        bandit=resolved_bandit,
        s0_layer=s0_layer or DefaultS0SubstrateLayer(),
        s1_advisor=s1_advisor,
        trust_store=trust_store,
        prompt_cache=prompt_cache,
    )


_CONTROL_PLANE_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "fractalpus/bus/",
    "fractalpus/routing/",
    "fractalpus/planner_council/",
    "scripts/config_loader.py",
    "fractalpus.config.json",
    "pyproject.toml",
)


@dataclass(frozen=True)
class TopologyRouteResult:
    """Semantic coupling & blast-radius topology routing decision.

    Never uses integer file count as a cutoff (3-Pillar Fractalpus Law):
    Programs own safety/disjointness facts; Intelligence (System-1 Jev or
    deterministic AST/module-boundary coupling fallback) owns topology routing.
    """

    topology: str  # "sniper_fast_lane" | "four_tier_with_council"
    requires_planner_council: bool
    coupling_score: float
    blast_radius: str  # "isolated" | "moderate" | "cross_subsystem_control_plane"
    is_disjoint: bool
    touches_control_plane: bool
    subsystems: tuple[str, ...]
    intelligence_source: str  # "jev_s1" | "deterministic_ast_coupling"
    model_slug: str
    reason: str


def _normalize_rel_path(raw: str) -> str:
    return str(raw or "").strip().replace("\\", "/").lstrip("./")


def _extract_subsystem(rel_path: str) -> str:
    norm = _normalize_rel_path(rel_path)
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "root"
    if len(parts) == 1:
        return "root"
    if parts[0] == "fractalpus" and len(parts) >= 2:
        return f"fractalpus/{parts[1]}"
    return parts[0]


def _is_control_plane_path(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path).lower()
    return any(norm == pfx or norm.startswith(pfx) for pfx in _CONTROL_PLANE_PREFIXES)


def _compute_ast_cross_edges(
    rel_paths: Sequence[str],
    repo_root: Path | None,
) -> int:
    """Count internal Python AST import edges between distinct target files."""
    if repo_root is None:
        return 0
    module_map: dict[str, str] = {}
    for rp in rel_paths:
        norm = _normalize_rel_path(rp)
        if norm.endswith(".py"):
            mod = norm[:-3].replace("/", ".")
            mod = mod.removesuffix(".__init__")
            module_map[mod] = norm
    if len(module_map) < 2:
        return 0
    edges: set[tuple[str, str]] = set()
    for mod, norm in module_map.items():
        fp = repo_root / norm
        if not fp.is_file():
            continue
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"), filename=norm)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            target_mod = ""
            if isinstance(node, ast.ImportFrom) and node.module:
                target_mod = node.module
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    cand = alias.name
                    if cand in module_map and module_map[cand] != norm:
                        edges.add((norm, module_map[cand]))
                continue
            if not target_mod:
                continue
            for known_mod, known_path in module_map.items():
                if known_path != norm and (
                    target_mod == known_mod or target_mod.startswith(f"{known_mod}.")
                ):
                    edges.add((norm, known_path))
    return len(edges)


def evaluate_semantic_coupling_route(
    target_paths: Sequence[str],
    *,
    repo_root: str | Path | None = None,
    lane_count: int = 1,
    touches_architecture: bool = False,
    shared_contracts: bool = False,
    is_disjoint: bool = True,
    jev_advisor: Any | None = None,
    prompt_cache: DistilledPromptCache | None = None,
) -> TopologyRouteResult:
    """Route a task to ``sniper_fast_lane`` or ``four_tier_with_council`` by semantic coupling.

    - Safe, disjoint multi-file codemods (including 60+ files with zero cross-file
      AST coupling and no control-plane escalation) route cleanly to
      ``sniper_fast_lane`` with ``requires_planner_council=False``.
    - Coupled cross-subsystem control-plane edits, explicit architectural /
      shared-contract changes, or non-disjoint multi-lane launches escalate to
      ``four_tier_with_council`` with ``requires_planner_council=True``.
    - When ``jev_advisor`` is supplied (hosted ``jev-1.16.0`` S1), its structured
      verdict is consulted first with deterministic AST fallback on error/None.
    """
    norm_paths = tuple(sorted({_normalize_rel_path(p) for p in target_paths if str(p).strip()}))
    subsystems = tuple(sorted({_extract_subsystem(p) for p in norm_paths}))
    touches_cp = any(_is_control_plane_path(p) for p in norm_paths)
    root_path = Path(repo_root) if repo_root is not None else None
    cross_edges = _compute_ast_cross_edges(norm_paths, root_path)

    # Compute coupling score purely from semantic/structural coupling, NEVER file count.
    coupling_score = 0.0
    if len(subsystems) > 1:
        coupling_score += min(0.35, 0.15 * (len(subsystems) - 1))
    if cross_edges > 0:
        coupling_score += min(0.4, 0.2 * cross_edges)
    if touches_cp:
        coupling_score += 0.25
    if touches_architecture or shared_contracts:
        coupling_score += 0.35
    if not is_disjoint:
        coupling_score += 0.3
    coupling_score = round(min(1.0, coupling_score), 3)

    if jev_advisor is not None:
        try:
            verdict: Any = None
            cache_system_prompt = "canonical_router.evaluate_semantic_coupling_route"
            cache_user_prompt = ""
            if prompt_cache is not None:
                cache_user_prompt = json.dumps(
                    {
                        "target_paths": list(norm_paths),
                        "subsystems": list(subsystems),
                        "touches_control_plane": touches_cp,
                        "cross_edges": cross_edges,
                        "coupling_score": coupling_score,
                        "touches_architecture": touches_architecture,
                        "shared_contracts": shared_contracts,
                        "is_disjoint": is_disjoint,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                cached_entry = prompt_cache.get(
                    model_slug=MODEL_SLUG_JEV_1_16_0,
                    system_prompt=cache_system_prompt,
                    user_prompt=cache_user_prompt,
                )
                if cached_entry is not None:
                    verdict = cached_entry.payload

            if verdict is None:
                verdict = jev_advisor(
                    target_paths=norm_paths,
                    subsystems=subsystems,
                    touches_control_plane=touches_cp,
                    cross_edges=cross_edges,
                    coupling_score=coupling_score,
                    touches_architecture=touches_architecture,
                    shared_contracts=shared_contracts,
                    is_disjoint=is_disjoint,
                    model=MODEL_SLUG_JEV_1_16_0,
                )
                if (
                    prompt_cache is not None
                    and isinstance(verdict, Mapping)
                    and verdict.get("topology")
                    in ("sniper_fast_lane", "four_tier_with_council")
                ):
                    prompt_cache.put(
                        model_slug=MODEL_SLUG_JEV_1_16_0,
                        system_prompt=cache_system_prompt,
                        user_prompt=cache_user_prompt,
                        payload=dict(verdict),
                    )
            if isinstance(verdict, Mapping) and verdict.get("topology") in (
                "sniper_fast_lane",
                "four_tier_with_council",
            ):
                topo = str(verdict["topology"])
                req_council = bool(
                    verdict.get("requires_planner_council", topo == "four_tier_with_council")
                )
                return TopologyRouteResult(
                    topology=topo,
                    requires_planner_council=req_council,
                    coupling_score=float(verdict.get("coupling_score", coupling_score)),
                    blast_radius=str(
                        verdict.get(
                            "blast_radius",
                            "cross_subsystem_control_plane"
                            if (touches_cp and len(subsystems) > 1)
                            else ("moderate" if coupling_score >= 0.4 else "isolated"),
                        )
                    ),
                    is_disjoint=is_disjoint,
                    touches_control_plane=touches_cp,
                    subsystems=subsystems,
                    intelligence_source="jev_s1",
                    model_slug=MODEL_SLUG_JEV_1_16_0,
                    reason=str(verdict.get("reason") or "jev_s1_semantic_coupling"),
                )
        except Exception:
            logger.debug("Jev advisor failed; falling back to deterministic AST coupling", exc_info=True)

    coupled_cross_cp = touches_cp and (len(subsystems) > 1 or cross_edges > 0)
    escalate = (
        int(lane_count) > 1
        or touches_architecture
        or shared_contracts
        or (not is_disjoint)
        or coupled_cross_cp
    )
    if escalate:
        reasons: list[str] = []
        if int(lane_count) > 1:
            reasons.append("multi_lane")
        if touches_architecture:
            reasons.append("touches_architecture")
        if shared_contracts:
            reasons.append("shared_contracts")
        if not is_disjoint:
            reasons.append("non_disjoint")
        if coupled_cross_cp:
            reasons.append("cross_subsystem_control_plane_coupling")
        blast_radius = (
            "cross_subsystem_control_plane"
            if coupled_cross_cp
            else "moderate"
        )
        return TopologyRouteResult(
            topology="four_tier_with_council",
            requires_planner_council=True,
            coupling_score=coupling_score,
            blast_radius=blast_radius,
            is_disjoint=is_disjoint,
            touches_control_plane=touches_cp,
            subsystems=subsystems,
            intelligence_source="deterministic_ast_coupling",
            model_slug=MODEL_SLUG_JEV_1_16_0,
            reason=",".join(reasons),
        )

    return TopologyRouteResult(
        topology="sniper_fast_lane",
        requires_planner_council=False,
        coupling_score=coupling_score,
        blast_radius="isolated" if coupling_score < 0.4 else "moderate",
        is_disjoint=is_disjoint,
        touches_control_plane=touches_cp,
        subsystems=subsystems,
        intelligence_source="deterministic_ast_coupling",
        model_slug=MODEL_SLUG_JEV_1_16_0,
        reason="disjoint_low_coupling_fast_lane",
    )


__all__ = [
    "MODEL_SLUG_DEEPSEEK_FLOOR",
    "PROMPT_CACHE_SCHEMA_VERSION",
    "CanonicalRouteRequest",
    "CanonicalRouteResult",
    "CanonicalRouter",
    "DefaultS0SubstrateLayer",
    "DistilledPromptCache",
    "DistilledPromptCacheEntry",
    "PromptCacheStats",
    "S0SubstrateLayer",
    "S1SemanticAdvisorLayer",
    "S2BanditCreditLayer",
    "SmartScriptTaskSpec",
    "SmartScriptTierReceipt",
    "SmartScriptTierRouter",
    "TierAvailabilitySignal",
    "TopologyRouteResult",
    "assert_model_not_banned",
    "build_default_router",
    "evaluate_semantic_coupling_route",
]
