"""4-System Speculative Execution Cascade and Live Pareto Meter.

Routes requests progressively across four execution substrates from lowest
latency/cost to highest capability:

    blood_s0 -> jev_s1 -> deepseek_s2a -> gemini_s2b

Lower tiers handle deterministic or high-confidence work speculatively,
escalating with structured hop receipts and fail-closed downgrade refusal
records when safety, confidence, ambiguity, or coupling thresholds require
higher-tier reasoning. The Live Pareto Meter persists per-run entries and
computes cost/latency/quality frontier summaries.
"""

from .pareto_meter import (
    DEFAULT_PARETO_METER_PATH,
    ParetoMeter,
    compute_pareto_frontier,
)
from .receipts import (
    ALL_SUBSTRATES,
    DEFAULT_REQUIRED_CONFIDENCE,
    HOP_OUTCOMES,
    RISK_TIERS,
    SUBSTRATE_BLOOD_S0,
    SUBSTRATE_DEEPSEEK_S2A,
    SUBSTRATE_GEMINI_S2B,
    SUBSTRATE_JEV_S1,
    SUBSTRATE_RANK,
    CascadeRequest,
    CascadeResult,
    DowngradeRefusalRecord,
    ParetoMeterEntry,
    SubstrateHopReceipt,
    utc_now_iso,
)
from .router import (
    DEFAULT_S2A_CACHE_DIR,
    OPENROUTER_CHAT_ENDPOINT,
    S0_TARGET_LATENCY_MS,
    S1_TARGET_LATENCY_MS,
    SpeculativeCascadeRouter,
    build_default_cascade_router,
    compute_s2a_cache_key,
    estimate_openrouter_floor_cost_usd,
)

__all__ = [
    "ALL_SUBSTRATES",
    "DEFAULT_PARETO_METER_PATH",
    "DEFAULT_REQUIRED_CONFIDENCE",
    "DEFAULT_S2A_CACHE_DIR",
    "HOP_OUTCOMES",
    "OPENROUTER_CHAT_ENDPOINT",
    "RISK_TIERS",
    "S0_TARGET_LATENCY_MS",
    "S1_TARGET_LATENCY_MS",
    "SUBSTRATE_BLOOD_S0",
    "SUBSTRATE_DEEPSEEK_S2A",
    "SUBSTRATE_GEMINI_S2B",
    "SUBSTRATE_JEV_S1",
    "SUBSTRATE_RANK",
    "CascadeRequest",
    "CascadeResult",
    "DowngradeRefusalRecord",
    "ParetoMeter",
    "ParetoMeterEntry",
    "SpeculativeCascadeRouter",
    "SubstrateHopReceipt",
    "build_default_cascade_router",
    "compute_pareto_frontier",
    "compute_s2a_cache_key",
    "estimate_openrouter_floor_cost_usd",
    "utc_now_iso",
]
