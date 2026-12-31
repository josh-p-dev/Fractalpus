"""SALE (Strategy-Bid Pre-Dispatch) and DALA (VCG Strategic Silence) auction engine.

Implements two mechanism-design primitives for Fractalpus multi-agent coordination:
- SALE: <=150-token structured strategy-bid pre-dispatch with exact 2D Pareto frontier
  selection over (expected_value_usd, -token_cost_usd) to avoid unnecessary flagship
  invocations while keeping a sniper bypass fast path.
- DALA: VCG-style strategic silence filter for shared ``/swarm`` boards that prices
  broadcast externalities against marginal information gain and enforces a hard
  safety exemption for critical envelope kinds.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import math
from pathlib import Path
import random
import re
from typing import Any

try:
    from fractalpus.comms.envelope import EnvelopeKind as _EnvelopeKind
except Exception:
    _EnvelopeKind = None  # type: ignore[assignment]

ORGAN_ID = "fractalpus.comms.sale_dala_auction"
DEFAULT_MAX_BID_TOKENS = 150
DEFAULT_TIER_PRICE_PER_1K_TOKENS_USD: dict[str, float] = {
    "worker": 0.002,
    "specialist": 0.005,
    "l2": 0.012,
    "l1": 0.025,
    "flagship": 0.060,
}
DEFAULT_FLAGSHIP_TIERS: frozenset[str] = frozenset({"flagship", "l0", "frontier"})
EXEMPT_ENVELOPE_KINDS: frozenset[str] = frozenset(
    {"BLOCKED", "CONTRACT_CHANGE", "SECURITY_P0", "DONE"}
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+|[^\sA-Za-z0-9_./:-]")
_WORD_RE = re.compile(r"[a-z0-9_./:-]+")
_PARETO_EPS = 1e-12
_JACCARD_DUP_THRESHOLD = 0.85

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "for",
        "from",
        "got",
        "has",
        "have",
        "here",
        "i",
        "in",
        "is",
        "it",
        "its",
        "just",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "same",
        "so",
        "still",
        "that",
        "the",
        "their",
        "them",
        "there",
        "this",
        "to",
        "too",
        "up",
        "us",
        "very",
        "was",
        "we",
        "were",
        "will",
        "with",
        "you",
        "your",
    }
)

_CHATTER_PHRASES: tuple[str, ...] = (
    "i agree",
    "agreed",
    "sounds good",
    "lgtm",
    "+1",
    "ack",
    "acknowledged",
    "status echo",
    "me too",
    "same here",
    "ditto",
    "will do",
    "got it",
    "ok",
    "okay",
    "thanks",
    "thank you",
    "copy",
    "roger",
    "no updates",
    "no change",
    "still working on it",
    "following up",
    "checking in",
    "all good",
    "looks good",
    "on it",
    "makes sense",
    "yep",
    "yes",
    "nope",
    "noted",
    "understood",
)

_CHATTER_TOKENS: frozenset[str] = frozenset(
    tok for phrase in _CHATTER_PHRASES for tok in _WORD_RE.findall(phrase)
) | _STOPWORDS


__all__ = [
    "ORGAN_ID",
    "DEFAULT_MAX_BID_TOKENS",
    "DEFAULT_TIER_PRICE_PER_1K_TOKENS_USD",
    "DEFAULT_FLAGSHIP_TIERS",
    "EXEMPT_ENVELOPE_KINDS",
    "build_decision_records",
    "count_text_tokens",
    "count_structured_bid_tokens",
    "StrategyBid",
    "SaleAuctionConfig",
    "BidEvaluation",
    "SaleAuctionResult",
    "compute_pareto_frontier",
    "run_sale_auction",
    "BoardMessage",
    "DalaFilterResult",
    "normalize_envelope_kind",
    "is_exempt_envelope_kind",
    "compute_externality_cost",
    "compute_marginal_info_gain",
    "evaluate_board_message",
    "filter_board_messages",
    "simulate_swarm_session",
]


def _short_receipt(tag: str, payload: str) -> str:
    digest = hashlib.sha256(f"{tag}:{payload}".encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{tag}-{digest}"


def build_decision_records(
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = True,
    producer_id: str = ORGAN_ID,
    provenance: str = "live_execution",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build paired DecisionContractV1 and DecisionEffectV1 telemetry payloads."""
    eff_producer = str(producer_id).strip() or ORGAN_ID
    eff_consumer = str(consumer_id).strip()
    if not eff_consumer or eff_consumer == eff_producer:
        eff_consumer = (
            "fractalpus.comms.router"
            if eff_producer != "fractalpus.comms.router"
            else f"{eff_producer}.consumer"
        )
    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": eff_producer,
        "identified_consumer": eff_consumer,
        "activation_mechanism": str(activation_mechanism),
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": eff_producer,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": str(provenance),
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    return contract, effect


def _emit_activation(
    *,
    phase: str,
    changed: bool,
    contract: dict[str, Any],
    effect: dict[str, Any],
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    ops_dir: str | Path | None = None,
    detail: dict[str, Any] | None = None,
    ledger_provenance: str = "live_execution",
) -> Any:
    """Fail-open emitter bridge to ``fractalpus.octopus_ledger.emitter``."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    try:
        return record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            ops_dir=ops_dir,
            provenance=ledger_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
        )
    except Exception:
        return None


def count_text_tokens(text: str) -> int:
    """Deterministic lightweight token counter using stdlib regex tokenization."""
    if not text:
        return 0
    total = 0
    for token in _TOKEN_RE.findall(str(text)):
        if len(token) <= 24:
            total += 1
        else:
            total += math.ceil(len(token) / 12)
    return total


def count_structured_bid_tokens(
    approach: str,
    expected_files: Sequence[str],
    verification_oracle: str,
) -> int:
    """Count total tokens across structured SALE bid fields."""
    total = count_text_tokens(approach)
    for file_path in expected_files:
        total += count_text_tokens(str(file_path))
    total += count_text_tokens(verification_oracle)
    return total


@dataclass(frozen=True)
class StrategyBid:
    """Structured strategy bid submitted before task dispatch in a SALE auction."""

    bidder_id: str
    model_tier: str
    overlay: str = "default"
    approach: str = ""
    expected_files: tuple[str, ...] = ()
    verification_oracle: str = ""
    estimated_tokens: int = 1000
    confidence: float = 0.5
    task_value_usd: float | None = None
    unit_token_cost_usd: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.expected_files, tuple):
            object.__setattr__(self, "expected_files", tuple(str(f) for f in self.expected_files))
        else:
            object.__setattr__(self, "expected_files", tuple(str(f) for f in self.expected_files))

        if isinstance(self.confidence, bool):
            raise TypeError(f"confidence must be a real number, not bool: {self.confidence!r}")
        conf = float(self.confidence)
        if not math.isfinite(conf):
            raise ValueError(f"confidence must be finite, got {self.confidence!r}")
        if conf < 0.0:
            conf = 0.0
        elif conf > 1.0:
            conf = 1.0
        object.__setattr__(self, "confidence", conf)

        if isinstance(self.estimated_tokens, bool):
            raise TypeError(
                f"estimated_tokens must be an int, not bool: {self.estimated_tokens!r}"
            )
        est_tokens = int(self.estimated_tokens)
        if est_tokens < 0:
            raise ValueError(f"estimated_tokens must be >= 0, got {self.estimated_tokens!r}")
        object.__setattr__(self, "estimated_tokens", est_tokens)

        if self.unit_token_cost_usd is not None:
            if isinstance(self.unit_token_cost_usd, bool):
                raise TypeError(
                    f"unit_token_cost_usd must be a real number, not bool: {self.unit_token_cost_usd!r}"
                )
            utc = float(self.unit_token_cost_usd)
            if not math.isfinite(utc) or utc < 0.0:
                raise ValueError(
                    f"unit_token_cost_usd must be finite and >= 0, got {self.unit_token_cost_usd!r}"
                )
            object.__setattr__(self, "unit_token_cost_usd", utc)

        if self.task_value_usd is not None:
            if isinstance(self.task_value_usd, bool):
                raise TypeError(
                    f"task_value_usd must be a real number, not bool: {self.task_value_usd!r}"
                )
            tv = float(self.task_value_usd)
            if not math.isfinite(tv) or tv < 0.0:
                raise ValueError(
                    f"task_value_usd must be finite and >= 0, got {self.task_value_usd!r}"
                )
            object.__setattr__(self, "task_value_usd", tv)

        if not isinstance(self.metadata, dict):
            object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "bidder_id": self.bidder_id,
            "model_tier": self.model_tier,
            "overlay": self.overlay,
            "approach": self.approach,
            "expected_files": list(self.expected_files),
            "verification_oracle": self.verification_oracle,
            "estimated_tokens": self.estimated_tokens,
            "confidence": self.confidence,
            "task_value_usd": self.task_value_usd,
            "unit_token_cost_usd": self.unit_token_cost_usd,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StrategyBid:
        if not isinstance(data, Mapping):
            raise TypeError(f"StrategyBid data must be a Mapping, got {type(data).__name__}")
        for req_key in ("bidder_id", "model_tier"):
            if req_key not in data or not str(data[req_key]).strip():
                raise ValueError(f"StrategyBid missing required field {req_key!r}")
        raw_files = data.get("expected_files", ())
        if isinstance(raw_files, str):
            files_tuple: tuple[str, ...] = (raw_files,)
        else:
            files_tuple = tuple(str(f) for f in raw_files)
        return cls(
            bidder_id=str(data["bidder_id"]),
            model_tier=str(data["model_tier"]),
            overlay=str(data.get("overlay", "default")),
            approach=str(data.get("approach", "")),
            expected_files=files_tuple,
            verification_oracle=str(data.get("verification_oracle", "")),
            estimated_tokens=int(data.get("estimated_tokens", 1000)),
            confidence=float(data.get("confidence", 0.5)),
            task_value_usd=(
                None if data.get("task_value_usd") is None else float(data["task_value_usd"])
            ),
            unit_token_cost_usd=(
                None
                if data.get("unit_token_cost_usd") is None
                else float(data["unit_token_cost_usd"])
            ),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class SaleAuctionConfig:
    """Configuration for a SALE pre-dispatch auction."""

    max_bid_tokens: int = DEFAULT_MAX_BID_TOKENS
    task_value_usd: float = 1.0
    sniper_bypass: bool = False
    tier_price_per_1k_tokens_usd: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_TIER_PRICE_PER_1K_TOKENS_USD)
    )
    flagship_tiers: frozenset[str] = DEFAULT_FLAGSHIP_TIERS
    use_jev: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.max_bid_tokens, bool):
            raise TypeError(
                f"max_bid_tokens must be an int, not bool: {self.max_bid_tokens!r}"
            )
        max_toks = int(self.max_bid_tokens)
        if max_toks < 1:
            raise ValueError(f"max_bid_tokens must be >= 1, got {self.max_bid_tokens!r}")
        object.__setattr__(self, "max_bid_tokens", max_toks)

        if isinstance(self.task_value_usd, bool):
            raise TypeError(
                f"task_value_usd must be a real number, not bool: {self.task_value_usd!r}"
            )
        tv = float(self.task_value_usd)
        if not math.isfinite(tv) or tv < 0.0:
            raise ValueError(
                f"task_value_usd must be finite and >= 0, got {self.task_value_usd!r}"
            )
        object.__setattr__(self, "task_value_usd", tv)

        validated_prices: dict[str, float] = {}
        for tier, raw_price in self.tier_price_per_1k_tokens_usd.items():
            if isinstance(raw_price, bool):
                raise TypeError(
                    f"tier price for {tier!r} must be a real number, not bool: {raw_price!r}"
                )
            price = float(raw_price)
            if not math.isfinite(price) or price < 0.0:
                raise ValueError(
                    f"tier price for {tier!r} must be finite and >= 0, got {raw_price!r}"
                )
            validated_prices[str(tier)] = price
        object.__setattr__(self, "tier_price_per_1k_tokens_usd", validated_prices)


@dataclass(frozen=True)
class BidEvaluation:
    """Evaluated outcome for a single strategy bid."""

    bidder_id: str
    model_tier: str
    overlay: str
    bid_token_count: int
    within_budget: bool
    expected_value_usd: float
    token_cost_usd: float
    net_utility_usd: float
    pareto_optimal: bool
    rejection_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bidder_id": self.bidder_id,
            "model_tier": self.model_tier,
            "overlay": self.overlay,
            "bid_token_count": self.bid_token_count,
            "within_budget": self.within_budget,
            "expected_value_usd": self.expected_value_usd,
            "token_cost_usd": self.token_cost_usd,
            "net_utility_usd": self.net_utility_usd,
            "pareto_optimal": self.pareto_optimal,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class SaleAuctionResult:
    """Aggregate result returned by ``run_sale_auction``."""

    winner: BidEvaluation | None
    ranked_evaluations: tuple[BidEvaluation, ...]
    pareto_frontier: tuple[BidEvaluation, ...]
    rejected_bids: tuple[BidEvaluation, ...]
    sniper_bypassed: bool
    flagship_avoided: bool
    estimated_savings_usd: float
    provenance: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "winner": None if self.winner is None else self.winner.to_dict(),
            "ranked_evaluations": [e.to_dict() for e in self.ranked_evaluations],
            "pareto_frontier": [e.to_dict() for e in self.pareto_frontier],
            "rejected_bids": [e.to_dict() for e in self.rejected_bids],
            "sniper_bypassed": self.sniper_bypassed,
            "flagship_avoided": self.flagship_avoided,
            "estimated_savings_usd": self.estimated_savings_usd,
            "provenance": self.provenance,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def compute_pareto_frontier(evaluations: Sequence[BidEvaluation]) -> list[BidEvaluation]:
    """Compute the exact 2D Pareto frontier over ``(expected_value_usd, -token_cost_usd)``."""
    eligible = list(evaluations)
    if not eligible:
        return []
    frontier: list[BidEvaluation] = []
    for candidate in eligible:
        dominated = False
        for other in eligible:
            if other is candidate:
                continue
            ge_value = other.expected_value_usd + _PARETO_EPS >= candidate.expected_value_usd
            le_cost = other.token_cost_usd <= candidate.token_cost_usd + _PARETO_EPS
            strictly_better = (
                other.expected_value_usd > candidate.expected_value_usd + _PARETO_EPS
                or other.token_cost_usd + _PARETO_EPS < candidate.token_cost_usd
            )
            if ge_value and le_cost and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(candidate)
    frontier.sort(key=lambda e: (-e.net_utility_usd, e.token_cost_usd, e.bidder_id))
    return frontier


def _tier_price_per_1k(model_tier: str, config: SaleAuctionConfig) -> float:
    norm_tier = model_tier.strip().lower()
    tier_map = {k.strip().lower(): float(v) for k, v in config.tier_price_per_1k_tokens_usd.items()}
    if norm_tier in tier_map:
        return tier_map[norm_tier]
    if norm_tier in {t.strip().lower() for t in config.flagship_tiers}:
        return tier_map.get("flagship", DEFAULT_TIER_PRICE_PER_1K_TOKENS_USD["flagship"])
    return tier_map.get("worker", DEFAULT_TIER_PRICE_PER_1K_TOKENS_USD["worker"])


def _flagship_baseline_price_per_1k(config: SaleAuctionConfig) -> float:
    tier_map = {k.strip().lower(): float(v) for k, v in config.tier_price_per_1k_tokens_usd.items()}
    if "flagship" in tier_map:
        return tier_map["flagship"]
    flagship_prices = [
        tier_map[t.strip().lower()]
        for t in config.flagship_tiers
        if t.strip().lower() in tier_map
    ]
    if flagship_prices:
        return max(flagship_prices)
    return DEFAULT_TIER_PRICE_PER_1K_TOKENS_USD["flagship"]


def _bid_token_cost(bid: StrategyBid, config: SaleAuctionConfig) -> float:
    if bid.unit_token_cost_usd is not None:
        return round(float(bid.estimated_tokens) * float(bid.unit_token_cost_usd), 8)
    tier_price = _tier_price_per_1k(bid.model_tier, config)
    return round((float(bid.estimated_tokens) / 1000.0) * tier_price, 8)


def _bid_expected_value(bid: StrategyBid, config: SaleAuctionConfig) -> float:
    task_value = float(config.task_value_usd if bid.task_value_usd is None else bid.task_value_usd)
    quality_factor = (
        0.4
        + (0.2 if bid.approach.strip() else 0.0)
        + (0.2 if bid.expected_files else 0.0)
        + (0.2 if bid.verification_oracle.strip() else 0.0)
    )
    return round(task_value * bid.confidence * quality_factor, 8)


def _coerce_bid(item: StrategyBid | Mapping[str, Any]) -> StrategyBid:
    if isinstance(item, StrategyBid):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"Expected StrategyBid or Mapping, got {type(item).__name__}")
    return StrategyBid.from_dict(item)


def run_sale_auction(
    bids: Sequence[StrategyBid | Mapping[str, Any]],
    config: SaleAuctionConfig | None = None,
    *,
    jev_scorer: Callable[[StrategyBid], float] | None = None,
    emit_telemetry: bool = True,
    ops_dir: str | Path | None = None,
    consumer_id: str = "fractalpus.comms.router",
) -> SaleAuctionResult:
    """Run a SALE <=150-token strategy-bid pre-dispatch auction."""
    cfg = config if config is not None else SaleAuctionConfig()
    coerced_bids = [_coerce_bid(b) for b in bids]
    flagship_tiers_lower = {t.strip().lower() for t in cfg.flagship_tiers}
    provenance = "deterministic_local"

    if not coerced_bids:
        receipt_id = _short_receipt("sale-empty", consumer_id)
        contract, effect = build_decision_records(
            consumer_id=consumer_id,
            activation_mechanism="sale_pre_dispatch_auction",
            before="bids=0",
            after="winner=none",
            receipt_id=receipt_id,
            changed=False,
            provenance="live_execution",
        )
        if emit_telemetry:
            _emit_activation(
                phase="dispatch",
                changed=False,
                contract=contract,
                effect=effect,
                ops_dir=ops_dir,
                detail={
                    "mode": "sale_auction",
                    "bid_count": 0,
                    "scoring_provenance": provenance,
                },
            )
        return SaleAuctionResult(
            winner=None,
            ranked_evaluations=(),
            pareto_frontier=(),
            rejected_bids=(),
            sniper_bypassed=False,
            flagship_avoided=False,
            estimated_savings_usd=0.0,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
        )

    if cfg.sniper_bypass:
        first_bid = coerced_bids[0]
        bid_tokens = count_structured_bid_tokens(
            first_bid.approach, first_bid.expected_files, first_bid.verification_oracle
        )
        exp_val = _bid_expected_value(first_bid, cfg)
        tok_cost = _bid_token_cost(first_bid, cfg)
        net_util = round(exp_val - tok_cost, 8)
        winner_eval = BidEvaluation(
            bidder_id=first_bid.bidder_id,
            model_tier=first_bid.model_tier,
            overlay=first_bid.overlay,
            bid_token_count=bid_tokens,
            within_budget=True,
            expected_value_usd=exp_val,
            token_cost_usd=tok_cost,
            net_utility_usd=net_util,
            pareto_optimal=True,
            rejection_reason=None,
        )
        flagship_avoided = first_bid.model_tier.strip().lower() not in flagship_tiers_lower
        flagship_costs = [
            _bid_token_cost(b, cfg)
            for b in coerced_bids
            if b.model_tier.strip().lower() in flagship_tiers_lower
        ]
        savings = (
            round(max(0.0, max(flagship_costs) - winner_eval.token_cost_usd), 8)
            if flagship_costs
            else 0.0
        )
        receipt_id = _short_receipt("sale-sniper", first_bid.bidder_id)
        contract, effect = build_decision_records(
            consumer_id=consumer_id,
            activation_mechanism="sale_sniper_bypass",
            before=f"bids={len(coerced_bids)}",
            after=f"sniper_winner={winner_eval.bidder_id}:{winner_eval.model_tier}",
            receipt_id=receipt_id,
            changed=True,
            provenance="live_execution",
        )
        if emit_telemetry:
            _emit_activation(
                phase="dispatch",
                changed=True,
                contract=contract,
                effect=effect,
                cost_usd_saved=savings,
                ops_dir=ops_dir,
                detail={
                    "mode": "sniper_bypass",
                    "winner": winner_eval.bidder_id,
                    "flagship_avoided": flagship_avoided,
                    "scoring_provenance": provenance,
                },
            )
        return SaleAuctionResult(
            winner=winner_eval,
            ranked_evaluations=(winner_eval,),
            pareto_frontier=(winner_eval,),
            rejected_bids=(),
            sniper_bypassed=True,
            flagship_avoided=flagship_avoided,
            estimated_savings_usd=savings,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
        )

    used_jev_score = False
    raw_eligible: list[tuple[BidEvaluation, StrategyBid]] = []
    rejected: list[BidEvaluation] = []
    flagship_costs: list[float] = []

    for bid in coerced_bids:
        bid_tokens = count_structured_bid_tokens(
            bid.approach, bid.expected_files, bid.verification_oracle
        )
        tok_cost = _bid_token_cost(bid, cfg)
        if bid_tokens > cfg.max_bid_tokens:
            exp_val = _bid_expected_value(bid, cfg)
            net_util = round(exp_val - tok_cost, 8)
            rejected.append(
                BidEvaluation(
                    bidder_id=bid.bidder_id,
                    model_tier=bid.model_tier,
                    overlay=bid.overlay,
                    bid_token_count=bid_tokens,
                    within_budget=False,
                    expected_value_usd=exp_val,
                    token_cost_usd=tok_cost,
                    net_utility_usd=net_util,
                    pareto_optimal=False,
                    rejection_reason=f"bid_exceeds_token_limit:{bid_tokens}>{cfg.max_bid_tokens}",
                )
            )
            continue

        if bid.model_tier.strip().lower() in flagship_tiers_lower:
            flagship_costs.append(tok_cost)

        if cfg.use_jev and jev_scorer is not None:
            try:
                scored_val = float(jev_scorer(bid))
            except Exception:
                exp_val = _bid_expected_value(bid, cfg)
            else:
                if math.isfinite(scored_val) and scored_val >= 0.0:
                    exp_val = round(scored_val, 8)
                    used_jev_score = True
                else:
                    exp_val = _bid_expected_value(bid, cfg)
        else:
            exp_val = _bid_expected_value(bid, cfg)

        net_util = round(exp_val - tok_cost, 8)
        raw_eligible.append(
            (
                BidEvaluation(
                    bidder_id=bid.bidder_id,
                    model_tier=bid.model_tier,
                    overlay=bid.overlay,
                    bid_token_count=bid_tokens,
                    within_budget=True,
                    expected_value_usd=exp_val,
                    token_cost_usd=tok_cost,
                    net_utility_usd=net_util,
                    pareto_optimal=False,
                    rejection_reason=None,
                ),
                bid,
            )
        )

    if used_jev_score:
        provenance = "hosted_jev_1_16_0"

    eligible_evals = [item[0] for item in raw_eligible]
    raw_frontier = compute_pareto_frontier(eligible_evals)
    frontier_ids = {id(ev) for ev in raw_frontier}

    bid_by_eval_id: dict[int, StrategyBid] = {}
    final_eligible: list[BidEvaluation] = []
    final_frontier: list[BidEvaluation] = []
    for ev, orig_bid in raw_eligible:
        is_opt = id(ev) in frontier_ids
        updated = BidEvaluation(
            bidder_id=ev.bidder_id,
            model_tier=ev.model_tier,
            overlay=ev.overlay,
            bid_token_count=ev.bid_token_count,
            within_budget=ev.within_budget,
            expected_value_usd=ev.expected_value_usd,
            token_cost_usd=ev.token_cost_usd,
            net_utility_usd=ev.net_utility_usd,
            pareto_optimal=is_opt,
            rejection_reason=ev.rejection_reason,
        )
        bid_by_eval_id[id(updated)] = orig_bid
        final_eligible.append(updated)
        if is_opt:
            final_frontier.append(updated)

    final_frontier.sort(key=lambda e: (-e.net_utility_usd, e.token_cost_usd, e.bidder_id))
    final_eligible.sort(
        key=lambda e: (-int(e.pareto_optimal), -e.net_utility_usd, e.token_cost_usd, e.bidder_id)
    )
    rejected.sort(key=lambda e: e.bidder_id)

    winner = final_frontier[0] if final_frontier else None
    flagship_avoided = (
        winner is not None and winner.model_tier.strip().lower() not in flagship_tiers_lower
    )

    if winner is None:
        savings = 0.0
    elif flagship_costs:
        savings = round(max(0.0, max(flagship_costs) - winner.token_cost_usd), 8)
    elif flagship_avoided:
        winner_bid = bid_by_eval_id.get(id(winner))
        winner_est_tokens = winner_bid.estimated_tokens if winner_bid is not None else 0
        baseline_flagship_cost = (
            float(winner_est_tokens) / 1000.0
        ) * _flagship_baseline_price_per_1k(cfg)
        savings = round(max(0.0, baseline_flagship_cost - winner.token_cost_usd), 8)
    else:
        savings = 0.0

    changed = winner is not None
    winner_label = f"{winner.bidder_id}:{winner.model_tier}" if winner is not None else "none"
    receipt_id = _short_receipt("sale-auction", f"{len(coerced_bids)}:{winner_label}")
    contract, effect = build_decision_records(
        consumer_id=consumer_id,
        activation_mechanism="sale_pre_dispatch_auction",
        before=f"bids={len(coerced_bids)},rejected={len(rejected)}",
        after=f"winner={winner_label},flagship_avoided={flagship_avoided}",
        receipt_id=receipt_id,
        changed=changed,
        provenance="live_execution",
    )
    if emit_telemetry:
        _emit_activation(
            phase="dispatch",
            changed=changed,
            contract=contract,
            effect=effect,
            cost_usd_saved=savings,
            ops_dir=ops_dir,
            detail={
                "mode": "sale_auction",
                "bid_count": len(coerced_bids),
                "rejected_count": len(rejected),
                "winner": winner.bidder_id if winner is not None else None,
                "flagship_avoided": flagship_avoided,
                "scoring_provenance": provenance,
            },
        )

    return SaleAuctionResult(
        winner=winner,
        ranked_evaluations=tuple(final_eligible + rejected),
        pareto_frontier=tuple(final_frontier),
        rejected_bids=tuple(rejected),
        sniper_bypassed=False,
        flagship_avoided=flagship_avoided,
        estimated_savings_usd=savings,
        provenance=provenance,
        decision_contract=contract,
        decision_effect=effect,
    )


def normalize_envelope_kind(kind: Any) -> str:
    """Normalize an envelope kind (Enum or string) to UPPER_SNAKE_CASE."""
    if isinstance(kind, Enum):
        raw = str(kind.value)
    elif _EnvelopeKind is not None and isinstance(kind, _EnvelopeKind):
        raw = str(kind.value)
    else:
        raw = str(kind)
    return raw.strip().upper().replace("-", "_").replace(" ", "_")


def is_exempt_envelope_kind(kind: Any) -> bool:
    """Return True if the envelope kind is exempt from DALA strategic silence."""
    return normalize_envelope_kind(kind) in EXEMPT_ENVELOPE_KINDS


@dataclass(frozen=True)
class BoardMessage:
    """Candidate message destined for a shared ``/swarm`` board."""

    message_id: str
    sender_id: str
    envelope_kind: Any
    content: str
    reported_value: float | None = None
    message_tokens: int | None = None
    blocker_delta: bool = False
    contract_delta: bool = False
    claims: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.claims, tuple):
            object.__setattr__(self, "claims", tuple(str(c) for c in self.claims))
        else:
            object.__setattr__(self, "claims", tuple(str(c) for c in self.claims))
        if self.reported_value is not None:
            if isinstance(self.reported_value, bool):
                raise TypeError(
                    f"reported_value must be a real number, not bool: {self.reported_value!r}"
                )
            rv = float(self.reported_value)
            if not math.isfinite(rv) or rv < 0.0:
                raise ValueError(
                    f"reported_value must be finite and >= 0, got {self.reported_value!r}"
                )
            object.__setattr__(self, "reported_value", rv)
        if self.message_tokens is not None:
            if isinstance(self.message_tokens, bool):
                raise TypeError(
                    f"message_tokens must be an int, not bool: {self.message_tokens!r}"
                )
            mt = int(self.message_tokens)
            if mt < 1:
                raise ValueError(f"message_tokens must be >= 1, got {self.message_tokens!r}")
            object.__setattr__(self, "message_tokens", mt)
        if not isinstance(self.metadata, dict):
            object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "sender_id": self.sender_id,
            "envelope_kind": normalize_envelope_kind(self.envelope_kind),
            "content": self.content,
            "reported_value": self.reported_value,
            "message_tokens": self.message_tokens,
            "blocker_delta": self.blocker_delta,
            "contract_delta": self.contract_delta,
            "claims": list(self.claims),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BoardMessage:
        if not isinstance(data, Mapping):
            raise TypeError(f"BoardMessage data must be a Mapping, got {type(data).__name__}")
        for req_key in ("message_id", "sender_id", "envelope_kind"):
            if req_key not in data or (
                isinstance(data[req_key], str) and not data[req_key].strip()
            ):
                raise ValueError(f"BoardMessage missing required field {req_key!r}")
        raw_claims = data.get("claims", ())
        claims_tuple = (raw_claims,) if isinstance(raw_claims, str) else tuple(str(c) for c in raw_claims)
        return cls(
            message_id=str(data["message_id"]),
            sender_id=str(data["sender_id"]),
            envelope_kind=data["envelope_kind"],
            content=str(data.get("content", "")),
            reported_value=(
                None if data.get("reported_value") is None else float(data["reported_value"])
            ),
            message_tokens=(
                None if data.get("message_tokens") is None else int(data["message_tokens"])
            ),
            blocker_delta=bool(data.get("blocker_delta", False)),
            contract_delta=bool(data.get("contract_delta", False)),
            claims=claims_tuple,
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class DalaFilterResult:
    """Decision record produced by ``evaluate_board_message``."""

    message_id: str
    envelope_kind: str
    allowed: bool
    strategic_silence: bool
    externality_exempt: bool
    message_tokens: int
    awake_readers: int
    externality_cost: float
    marginal_info_gain: float
    reported_value: float
    critical_threshold: float
    vcg_payment: float
    reason: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "envelope_kind": self.envelope_kind,
            "allowed": self.allowed,
            "strategic_silence": self.strategic_silence,
            "externality_exempt": self.externality_exempt,
            "message_tokens": self.message_tokens,
            "awake_readers": self.awake_readers,
            "externality_cost": self.externality_cost,
            "marginal_info_gain": self.marginal_info_gain,
            "reported_value": self.reported_value,
            "critical_threshold": self.critical_threshold,
            "vcg_payment": self.vcg_payment,
            "reason": self.reason,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def compute_externality_cost(
    *,
    awake_readers: int,
    reader_context_token_price: float,
    message_tokens: int,
) -> float:
    """Compute broadcast externality cost imposed on awake board readers."""
    if isinstance(awake_readers, bool):
        raise TypeError(f"awake_readers must be an int, not bool: {awake_readers!r}")
    if isinstance(reader_context_token_price, bool):
        raise TypeError(
            "reader_context_token_price must be a real number, not bool: "
            f"{reader_context_token_price!r}"
        )
    if isinstance(message_tokens, bool):
        raise TypeError(f"message_tokens must be an int, not bool: {message_tokens!r}")
    readers = int(awake_readers)
    price = float(reader_context_token_price)
    tokens = int(message_tokens)
    if readers < 0:
        raise ValueError(f"awake_readers must be >= 0, got {awake_readers!r}")
    if not math.isfinite(price) or price < 0.0:
        raise ValueError(
            f"reader_context_token_price must be finite and >= 0, got {reader_context_token_price!r}"
        )
    if tokens < 1:
        raise ValueError(f"message_tokens must be >= 1, got {message_tokens!r}")
    return float(readers) * price * float(tokens)


def _content_tokens(text: str) -> set[str]:
    return {tok for tok in _WORD_RE.findall(str(text).lower()) if tok not in _STOPWORDS}


def _is_chatter_only(content: str) -> bool:
    stripped = str(content).strip().lower()
    if not stripped:
        return True
    cleaned = re.sub(r"[^\w\s+-]+", " ", stripped)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return True
    if cleaned in _CHATTER_PHRASES:
        return True
    for phrase in _CHATTER_PHRASES:
        if cleaned.startswith(phrase + " ") or cleaned.endswith(" " + phrase):
            remainder = cleaned.replace(phrase, " ").strip()
            if not remainder:
                return True
            if all(tok in _CHATTER_TOKENS for tok in _WORD_RE.findall(remainder)):
                return True
    tokens = _WORD_RE.findall(cleaned)
    if not tokens:
        return True
    return all(tok in _CHATTER_TOKENS for tok in tokens)


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def compute_marginal_info_gain(
    content: str,
    *,
    prior_claims: Sequence[str] = (),
    claims: Sequence[str] = (),
    blocker_delta: bool = False,
    contract_delta: bool = False,
    token_weight: float = 0.002,
    claim_weight: float = 0.02,
    blocker_weight: float = 0.15,
    contract_weight: float = 0.15,
) -> float:
    """Estimate marginal information gain of a board message over prior claims."""
    for _name, _raw in (
        ("token_weight", token_weight),
        ("claim_weight", claim_weight),
        ("blocker_weight", blocker_weight),
        ("contract_weight", contract_weight),
    ):
        if isinstance(_raw, bool):
            raise TypeError(f"{_name} must be a real number, not bool: {_raw!r}")
        _val = float(_raw)
        if not math.isfinite(_val) or _val < 0.0:
            raise ValueError(f"{_name} must be finite and >= 0, got {_raw!r}")

    prior_token_sets: list[set[str]] = []
    prior_vocab: set[str] = set()
    prior_claim_norms: set[str] = set()
    for prior in prior_claims:
        norm_prior = str(prior).strip().lower()
        if not norm_prior:
            continue
        prior_claim_norms.add(norm_prior)
        toks = _content_tokens(norm_prior)
        if toks:
            prior_token_sets.append(toks)
            prior_vocab.update(toks)

    chatter_only = _is_chatter_only(content)
    msg_tokens = set() if chatter_only else _content_tokens(content)

    is_near_duplicate = False
    if msg_tokens:
        for prior_toks in prior_token_sets:
            if _jaccard(msg_tokens, prior_toks) >= _JACCARD_DUP_THRESHOLD:
                is_near_duplicate = True
                break

    novel_token_count = 0 if (chatter_only or is_near_duplicate) else len(msg_tokens - prior_vocab)
    seen_novel_claims: set[str] = set()
    for claim in claims:
        norm_claim = str(claim).strip().lower()
        if norm_claim and norm_claim not in prior_claim_norms and norm_claim not in seen_novel_claims:
            seen_novel_claims.add(norm_claim)
    novel_claim_count = len(seen_novel_claims)

    gain = (
        novel_token_count * float(token_weight)
        + novel_claim_count * float(claim_weight)
        + (float(blocker_weight) if blocker_delta else 0.0)
        + (float(contract_weight) if contract_delta else 0.0)
    )
    return round(gain, 8)


def _coerce_message(item: BoardMessage | Mapping[str, Any]) -> BoardMessage:
    if isinstance(item, BoardMessage):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"Expected BoardMessage or Mapping, got {type(item).__name__}")
    return BoardMessage.from_dict(item)


def evaluate_board_message(
    message: BoardMessage | Mapping[str, Any],
    *,
    awake_readers: int = 4,
    reader_context_token_price: float = 0.0005,
    prior_claims: Sequence[str] = (),
    emit_telemetry: bool = True,
    ops_dir: str | Path | None = None,
    consumer_id: str = "fractalpus.comms.router",
) -> DalaFilterResult:
    """Evaluate a single board message under DALA VCG strategic silence."""
    msg = _coerce_message(message)
    norm_kind = normalize_envelope_kind(msg.envelope_kind)
    msg_tokens = (
        int(msg.message_tokens)
        if msg.message_tokens is not None
        else max(1, count_text_tokens(msg.content))
    )
    reported = 0.0 if msg.reported_value is None else float(msg.reported_value)
    if not math.isfinite(reported) or reported < 0.0:
        raise ValueError(
            f"reported_value must be finite and >= 0, got {msg.reported_value!r}"
        )

    if is_exempt_envelope_kind(msg.envelope_kind):
        reason = f"externality_exempt:{norm_kind}"
        receipt_id = _short_receipt("dala-exempt", f"{msg.message_id}:{norm_kind}")
        contract, effect = build_decision_records(
            consumer_id=consumer_id,
            activation_mechanism="dala_safety_exemption",
            before=f"kind={norm_kind},tokens={msg_tokens}",
            after="allowed=True,externality_exempt=True",
            receipt_id=receipt_id,
            changed=False,
            provenance="live_execution",
        )
        if emit_telemetry:
            _emit_activation(
                phase="board_filter",
                changed=False,
                contract=contract,
                effect=effect,
                ops_dir=ops_dir,
                detail={"message_id": msg.message_id, "envelope_kind": norm_kind, "exempt": True},
            )
        return DalaFilterResult(
            message_id=msg.message_id,
            envelope_kind=norm_kind,
            allowed=True,
            strategic_silence=False,
            externality_exempt=True,
            message_tokens=msg_tokens,
            awake_readers=int(awake_readers),
            externality_cost=0.0,
            marginal_info_gain=0.0,
            reported_value=reported,
            critical_threshold=0.0,
            vcg_payment=0.0,
            reason=reason,
            decision_contract=contract,
            decision_effect=effect,
        )

    externality = compute_externality_cost(
        awake_readers=awake_readers,
        reader_context_token_price=reader_context_token_price,
        message_tokens=msg_tokens,
    )
    info_gain = compute_marginal_info_gain(
        msg.content,
        prior_claims=prior_claims,
        claims=msg.claims,
        blocker_delta=msg.blocker_delta,
        contract_delta=msg.contract_delta,
    )
    critical_threshold = max(0.0, externality - info_gain)
    allowed = (reported + info_gain + _PARETO_EPS) >= externality

    if allowed:
        strategic_silence = False
        vcg_payment = round(critical_threshold, 8)
        reason = "vcg_broadcast_approved"
    else:
        strategic_silence = True
        vcg_payment = 0.0
        reason = "strategic_silence_below_externality"

    receipt_id = _short_receipt("dala-eval", f"{msg.message_id}:{int(allowed)}:{msg_tokens}")
    contract, effect = build_decision_records(
        consumer_id=consumer_id,
        activation_mechanism="dala_vcg_strategic_silence",
        before=f"kind={norm_kind},tokens={msg_tokens},E={externality:.6f}",
        after=f"allowed={allowed},G={info_gain:.6f},pay={vcg_payment:.6f}",
        receipt_id=receipt_id,
        changed=strategic_silence,
        provenance="live_execution",
    )
    if emit_telemetry:
        _emit_activation(
            phase="board_filter",
            changed=strategic_silence,
            contract=contract,
            effect=effect,
            tokens_saved_est=(msg_tokens * int(awake_readers)) if strategic_silence else 0,
            cost_usd_saved=externality if strategic_silence else 0.0,
            ops_dir=ops_dir,
            detail={
                "message_id": msg.message_id,
                "envelope_kind": norm_kind,
                "allowed": allowed,
                "strategic_silence": strategic_silence,
            },
        )

    return DalaFilterResult(
        message_id=msg.message_id,
        envelope_kind=norm_kind,
        allowed=allowed,
        strategic_silence=strategic_silence,
        externality_exempt=False,
        message_tokens=msg_tokens,
        awake_readers=int(awake_readers),
        externality_cost=round(externality, 8),
        marginal_info_gain=round(info_gain, 8),
        reported_value=round(reported, 8),
        critical_threshold=round(critical_threshold, 8),
        vcg_payment=vcg_payment,
        reason=reason,
        decision_contract=contract,
        decision_effect=effect,
    )


def filter_board_messages(
    messages: Sequence[BoardMessage | Mapping[str, Any]],
    *,
    awake_readers: int = 4,
    reader_context_token_price: float = 0.0005,
    prior_claims: Sequence[str] = (),
    emit_telemetry: bool = True,
    ops_dir: str | Path | None = None,
    consumer_id: str = "fractalpus.comms.router",
) -> dict[str, Any]:
    """Filter a sequence of board messages sequentially under DALA strategic silence."""
    seen_claims: list[str] = [str(c) for c in prior_claims if str(c).strip()]
    results: list[DalaFilterResult] = []
    allowed_count = 0
    suppressed_count = 0
    exempt_count = 0
    tokens_baseline = 0
    tokens_allowed = 0
    total_vcg_payments = 0.0

    for raw_msg in messages:
        msg = _coerce_message(raw_msg)
        res = evaluate_board_message(
            msg,
            awake_readers=awake_readers,
            reader_context_token_price=reader_context_token_price,
            prior_claims=seen_claims,
            emit_telemetry=False,
            ops_dir=ops_dir,
            consumer_id=consumer_id,
        )
        results.append(res)
        tokens_baseline += res.message_tokens
        if res.externality_exempt:
            exempt_count += 1
        if res.allowed:
            allowed_count += 1
            tokens_allowed += res.message_tokens
            total_vcg_payments += res.vcg_payment
            if not res.externality_exempt:
                if msg.content.strip():
                    seen_claims.append(msg.content)
                for claim in msg.claims:
                    if claim.strip():
                        seen_claims.append(claim)
        else:
            suppressed_count += 1

    token_reduction_pct = (
        round(((tokens_baseline - tokens_allowed) / float(tokens_baseline)) * 100.0, 4)
        if tokens_baseline > 0
        else 0.0
    )
    total_vcg_payments = round(total_vcg_payments, 8)
    changed = suppressed_count > 0
    tokens_saved = max(0, tokens_baseline - tokens_allowed) * int(awake_readers)
    cost_saved = round(float(tokens_saved) * float(reader_context_token_price), 8)
    receipt_id = _short_receipt(
        "dala-batch", f"{len(results)}:{allowed_count}:{suppressed_count}"
    )
    contract, effect = build_decision_records(
        consumer_id=consumer_id,
        activation_mechanism="dala_board_batch_filter",
        before=f"messages={len(results)},tokens={tokens_baseline}",
        after=f"allowed={allowed_count},suppressed={suppressed_count},tokens={tokens_allowed}",
        receipt_id=receipt_id,
        changed=changed,
        provenance="live_execution",
    )
    if emit_telemetry:
        _emit_activation(
            phase="board_filter",
            changed=changed,
            contract=contract,
            effect=effect,
            tokens_saved_est=tokens_saved,
            cost_usd_saved=cost_saved,
            ops_dir=ops_dir,
            detail={
                "messages": len(results),
                "allowed_count": allowed_count,
                "suppressed_count": suppressed_count,
                "exempt_count": exempt_count,
                "token_reduction_pct": token_reduction_pct,
            },
        )

    return {
        "results": results,
        "allowed_count": allowed_count,
        "suppressed_count": suppressed_count,
        "exempt_count": exempt_count,
        "tokens_baseline": tokens_baseline,
        "tokens_allowed": tokens_allowed,
        "token_reduction_pct": token_reduction_pct,
        "total_vcg_payments": total_vcg_payments,
        "decision_contract": contract,
        "decision_effect": effect,
    }


def simulate_swarm_session(
    *,
    workers: int = 6,
    tasks: int = 10,
    seed: int = 42,
    reader_context_token_price: float = 0.0005,
    max_bid_tokens: int = DEFAULT_MAX_BID_TOKENS,
    emit_telemetry: bool = True,
    ops_dir: str | Path | None = None,
    consumer_id: str = "fractalpus.comms.router",
) -> dict[str, Any]:
    """Run a deterministic end-to-end SALE + DALA swarm coordination simulation."""
    rng = random.Random(seed)
    n_workers = max(2, int(workers))
    n_tasks = max(1, int(tasks))
    awake_readers = max(1, n_workers - 1)

    sale_savings_usd = 0.0
    flagship_invocations_baseline = n_tasks
    flagship_invocations_routed = 0

    for task_idx in range(n_tasks):
        est_tokens = rng.randint(1800, 4200)
        needs_flagship = (task_idx % 5 == 0) and rng.random() < 0.5
        worker_conf = 0.52 if needs_flagship else round(rng.uniform(0.76, 0.90), 3)
        specialist_conf = 0.60 if needs_flagship else round(rng.uniform(0.82, 0.94), 3)
        l2_conf = 0.72 if needs_flagship else round(rng.uniform(0.85, 0.95), 3)
        flagship_conf = round(rng.uniform(0.95, 0.99), 3)

        verbose_approach = " ".join(
            f"detailed_step_{i}_verifying_invariant_across_module_{task_idx}" for i in range(60)
        )
        bids = [
            StrategyBid(
                bidder_id=f"worker-{task_idx}",
                model_tier="worker",
                overlay="fast_leaf",
                approach=f"Patch scoped logic for task {task_idx} using minimal edit.",
                expected_files=(f"fractalpus/module_{task_idx}.py",),
                verification_oracle=f"pytest tests/test_task_{task_idx}.py",
                estimated_tokens=est_tokens,
                confidence=worker_conf,
                task_value_usd=1.0,
            ),
            StrategyBid(
                bidder_id=f"specialist-{task_idx}",
                model_tier="specialist",
                overlay="domain_specialist",
                approach=f"Refactor edge cases for task {task_idx} with targeted assertions.",
                expected_files=(f"fractalpus/module_{task_idx}.py", f"tests/test_task_{task_idx}.py"),
                verification_oracle=f"pytest tests/test_task_{task_idx}.py -q",
                estimated_tokens=est_tokens,
                confidence=specialist_conf,
                task_value_usd=1.0,
            ),
            StrategyBid(
                bidder_id=f"l2-{task_idx}",
                model_tier="l2",
                overlay="coordinator",
                approach=f"Coordinate cross-file validation for task {task_idx}.",
                expected_files=(f"fractalpus/module_{task_idx}.py",),
                verification_oracle=f"pytest tests/test_task_{task_idx}.py",
                estimated_tokens=int(est_tokens * 1.1),
                confidence=l2_conf,
                task_value_usd=1.0,
            ),
            StrategyBid(
                bidder_id=f"flagship-{task_idx}",
                model_tier="flagship",
                overlay="deep_architect",
                approach=f"Full architectural synthesis for task {task_idx}.",
                expected_files=(f"fractalpus/module_{task_idx}.py",),
                verification_oracle=f"pytest tests/test_task_{task_idx}.py",
                estimated_tokens=int(est_tokens * 1.3),
                confidence=flagship_conf,
                task_value_usd=1.0,
            ),
            StrategyBid(
                bidder_id=f"overbudget-{task_idx}",
                model_tier="l1",
                overlay="verbose",
                approach=verbose_approach,
                expected_files=(f"fractalpus/module_{task_idx}.py",),
                verification_oracle=f"pytest tests/test_task_{task_idx}.py",
                estimated_tokens=est_tokens,
                confidence=0.92,
                task_value_usd=1.0,
            ),
        ]
        cfg = SaleAuctionConfig(max_bid_tokens=max_bid_tokens, task_value_usd=1.0)
        sale_res = run_sale_auction(
            bids,
            cfg,
            emit_telemetry=False,
            ops_dir=ops_dir,
            consumer_id=consumer_id,
        )
        if sale_res.winner is None or not sale_res.flagship_avoided:
            flagship_invocations_routed += 1
        sale_savings_usd += sale_res.estimated_savings_usd

    sale_savings_usd = round(sale_savings_usd, 8)
    flagship_reduction_pct = round(
        ((flagship_invocations_baseline - flagship_invocations_routed) / float(flagship_invocations_baseline))
        * 100.0,
        4,
    )

    chatter_pool = (
        "i agree sounds good",
        "lgtm +1 thanks",
        "ack will do got it",
        "still working on it no updates",
        "noted copy roger",
    )
    board_messages: list[BoardMessage] = []
    msg_counter = 0

    for task_idx in range(n_tasks):
        finding_text = (
            f"Root cause isolated in scheduler_{task_idx}: lock contention on shard_{task_idx} "
            f"triggered retry backoff latency spike."
        )
        board_messages.append(
            BoardMessage(
                message_id=f"msg-{msg_counter}",
                sender_id=f"worker-{task_idx % n_workers}",
                envelope_kind="FINDING",
                content=finding_text,
                reported_value=0.05,
                blocker_delta=(task_idx % 3 == 0),
                claims=(f"root_cause:scheduler_{task_idx}",),
            )
        )
        msg_counter += 1

        # Duplicate status echo immediately following the finding.
        board_messages.append(
            BoardMessage(
                message_id=f"msg-{msg_counter}",
                sender_id=f"worker-{(task_idx + 1) % n_workers}",
                envelope_kind="STATUS",
                content=finding_text,
                reported_value=0.0,
                claims=(f"root_cause:scheduler_{task_idx}",),
            )
        )
        msg_counter += 1

        # Redundant chatter message.
        chatter = chatter_pool[rng.randrange(len(chatter_pool))]
        board_messages.append(
            BoardMessage(
                message_id=f"msg-{msg_counter}",
                sender_id=f"worker-{(task_idx + 2) % n_workers}",
                envelope_kind="STATUS",
                content=chatter,
                reported_value=0.0,
            )
        )
        msg_counter += 1

    # Always include all 4 exempt safety envelope kinds.
    exempt_samples: tuple[tuple[str, str], ...] = (
        ("BLOCKED", "Blocked on missing migration checksum for shard_0 schema gate."),
        ("CONTRACT_CHANGE", "Updated envelope schema field retry_budget_ms to integer default 500."),
        ("SECURITY_P0", "Detected unsanitized token echo in diagnostic trace path; patch ready."),
        ("DONE", "Completed disjoint module edits and passed unit test suite."),
    )
    for kind, body in exempt_samples:
        board_messages.append(
            BoardMessage(
                message_id=f"msg-safety-{kind.lower()}",
                sender_id="worker-0",
                envelope_kind=kind,
                content=body,
                reported_value=0.0,
                blocker_delta=(kind == "BLOCKED"),
                contract_delta=(kind == "CONTRACT_CHANGE"),
            )
        )

    board_out = filter_board_messages(
        board_messages,
        awake_readers=awake_readers,
        reader_context_token_price=reader_context_token_price,
        emit_telemetry=False,
        ops_dir=ops_dir,
        consumer_id=consumer_id,
    )
    safety_results = [
        r for r in board_out["results"] if r.envelope_kind in EXEMPT_ENVELOPE_KINDS
    ]
    safety_envelopes_total = len(safety_results)
    safety_envelopes_dropped = sum(1 for r in safety_results if not r.allowed)

    tokens_saved = max(0, board_out["tokens_baseline"] - board_out["tokens_allowed"])
    board_savings_usd = round(
        float(tokens_saved) * float(awake_readers) * float(reader_context_token_price), 8
    )
    net_savings_usd = round(sale_savings_usd + board_savings_usd, 8)
    provenance = "deterministic_local"

    receipt_id = _short_receipt("sim-sale-dala", f"{seed}:{n_workers}:{n_tasks}")
    contract, effect = build_decision_records(
        consumer_id=consumer_id,
        activation_mechanism="sale_dala_swarm_simulation",
        before=f"board_tokens={board_out['tokens_baseline']},flagship={flagship_invocations_baseline}",
        after=(
            f"board_tokens={board_out['tokens_allowed']},"
            f"flagship={flagship_invocations_routed},net_saved={net_savings_usd}"
        ),
        receipt_id=receipt_id,
        changed=False,
        provenance="synthetic_test",
    )
    if emit_telemetry:
        _emit_activation(
            phase="simulation",
            changed=False,
            contract=contract,
            effect=effect,
            tokens_saved_est=0,
            cost_usd_saved=0.0,
            ops_dir=ops_dir,
            ledger_provenance="synthetic_test",
            detail={
                "seed": seed,
                "workers": n_workers,
                "tasks": n_tasks,
                "board_token_reduction_pct": board_out["token_reduction_pct"],
                "flagship_reduction_pct": flagship_reduction_pct,
                "safety_envelopes_dropped": safety_envelopes_dropped,
                "scoring_provenance": provenance,
            },
        )

    return {
        "seed": seed,
        "workers": n_workers,
        "tasks": n_tasks,
        "board_tokens_baseline": board_out["tokens_baseline"],
        "board_tokens_filtered": board_out["tokens_allowed"],
        "board_token_reduction_pct": board_out["token_reduction_pct"],
        "flagship_invocations_baseline": flagship_invocations_baseline,
        "flagship_invocations_routed": flagship_invocations_routed,
        "flagship_reduction_pct": flagship_reduction_pct,
        "safety_envelopes_total": safety_envelopes_total,
        "safety_envelopes_dropped": safety_envelopes_dropped,
        "sale_savings_usd": sale_savings_usd,
        "board_savings_usd": board_savings_usd,
        "net_savings_usd": net_savings_usd,
        "provenance": provenance,
        "decision_contract": contract,
        "decision_effect": effect,
    }
