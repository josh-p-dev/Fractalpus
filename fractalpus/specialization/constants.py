"""Shared constants and SSOT hosted Jev pricing profile for specialization (L0)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

try:  # pragma: no cover - SSOT hosted jev-1.16.0 pricing import
    from fractalpus.budget.ledger import (
        HOSTED_JEV_ENDPOINT,
        HOSTED_JEV_MODEL_ID,
        HOSTED_JEV_PRICING_BASIS,
        TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        estimate_hosted_jev_cost_usd,
    )
except ImportError:
    HOSTED_JEV_MODEL_ID = "jev-1.16.0"
    HOSTED_JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
    HOSTED_JEV_PRICING_BASIS = "typesafe_std_2027_0.042_per_1M_in_0_out"
    TYPESAFE_STD_2027_INPUT_USD_PER_1M = 0.042
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M = 0.0

    def estimate_hosted_jev_cost_usd(  # type: ignore[misc]
        input_tokens: int | None,
        output_tokens: int | None = 0,
        *,
        cache_hit: bool = False,
    ) -> float | None:
        """Fallback estimate for hosted jev-1.16.0 cost under TypeSafe Std 2027 pricing."""
        if cache_hit:
            return 0.0
        if input_tokens is None and output_tokens is None:
            return None
        in_tok = max(0, int(input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        return round(
            in_tok * (TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000)
            + out_tok * (TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000),
            10,
        )


# ---------------------------------------------------------------------------
# Core Selection & Overlay Constants
# ---------------------------------------------------------------------------

DEFAULT_ABSTAIN_THRESHOLD: float = 0.55
DEFAULT_BASELINE_COST_USD: float = 0.05
MAX_RATIONALE_CHARS: int = 400
DEFAULT_STORE_DIR: Path = Path(".ops") / "specialization"

_WILSON_Z_95: float = 1.959963984540054
_STALE_STATUSES: frozenset[str] = frozenset(
    {"superseded", "expired", "deprecated", "inactive", "archived"}
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

VALID_COST_PROVENANCES: frozenset[str] = frozenset(
    {"hosted_api_receipt", "deterministic_rule", "unmeasured"}
)

# Canonical hosted jev-1.16.0 (TypeSafe Std 2027) pricing & latency constants.
JEV_HOSTED_MODEL_ID: str = HOSTED_JEV_MODEL_ID
JEV_PRICING_PROFILE_NAME: str = "TypeSafe Std 2027"
JEV_INPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_INPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000
JEV_OUTPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_OUTPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000
JEV_TEXT_LATENCY_P50_MS: float = 134.5
JEV_VISION_LATENCY_P50_MS: float = 402.0
JEV_VISION_LATENCY_P95_MS: float = 2037.0
JEV_HOSTED_PROFILE: dict[str, Any] = {
    "model_id": JEV_HOSTED_MODEL_ID,
    "endpoint": HOSTED_JEV_ENDPOINT,
    "pricing_profile": JEV_PRICING_PROFILE_NAME,
    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
    "input_usd_per_1m_tokens": JEV_INPUT_USD_PER_1M_TOKENS,
    "input_usd_per_token": JEV_INPUT_USD_PER_TOKEN,
    "output_usd_per_1m_tokens": JEV_OUTPUT_USD_PER_1M_TOKENS,
    "output_usd_per_token": JEV_OUTPUT_USD_PER_TOKEN,
    "text_latency_p50_ms": JEV_TEXT_LATENCY_P50_MS,
    "vision_latency_p50_ms": JEV_VISION_LATENCY_P50_MS,
    "vision_latency_p95_ms": JEV_VISION_LATENCY_P95_MS,
    "cost_provenance": "hosted_api_receipt",
}


def estimate_jev_hosted_cost_usd(input_tokens: int, output_tokens: int = 0) -> float:
    """Estimate hosted jev-1.16.0 cost in USD using the TypeSafe Std 2027 profile."""
    est = estimate_hosted_jev_cost_usd(
        max(0, int(input_tokens)),
        max(0, int(output_tokens)),
    )
    return 0.0 if est is None else float(est)


_VALID_BANDIT_ALGORITHMS: frozenset[str] = frozenset({"thompson", "ucb", "hybrid"})

_DEFAULT_UNIVERSAL_BANNED: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)
_DEFAULT_CHILD_ONLY_BANNED: tuple[str, ...] = ("carbon", "neon-xhigh")
_DEFAULT_TIER_MODELS: dict[str, str] = {
    "l0": "gemini-4-neon-high",
    "l1": "gemini-helium-high",
    "l2": "gemini-helium-medium",
    "l3": "gemini-helium-medium",
    "l3_subagent": "gemini-helium-low",
    "worker": "gemini-helium-low",
    "subagent": "gemini-helium-low",
    "peer_sniper": "gpt-6.3-astra",
}
_TIER_ALIASES: dict[str, str] = {
    "0": "l0",
    "level0": "l0",
    "level-0": "l0",
    "1": "l1",
    "level1": "l1",
    "level-1": "l1",
    "2": "l2",
    "level2": "l2",
    "level-2": "l2",
    "3": "l3",
    "level3": "l3",
    "level-3": "l3",
    "level_3": "l3",
    "l3-subagent": "l3_subagent",
    "swarm": "worker",
    "swarm_worker": "worker",
    "specialist": "worker",
}

CORE_WORKFLOW_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
)

_MIN_OVERLAY_CHARS: int = 100
_HARD_MAX_OVERLAY_CHARS: int = 1200

VALID_SQUAD_STATES: frozenset[str] = frozenset(
    {"PROPOSED", "SHADOW_EVAL", "ACTIVE", "REFINED", "RETIRED"}
)
VALID_SQUAD_TOPOLOGIES: frozenset[str] = frozenset(
    {"horizontal_vertical", "parallel_specialists", "architect_build_verify"}
)
_READ_ONLY_ROLES: frozenset[str] = frozenset(
    {"verifier", "mutation_verifier", "skeptic", "researcher"}
)
