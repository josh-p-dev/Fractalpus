"""Embedded OpenRouter System-2 organ and CognitiveTriad composition."""

from __future__ import annotations

from fractalpus.intel.openrouter_client import (
    DEFAULT_BUDGET_REL_PATH,
    DEFAULT_CACHE_REL_PATH,
    DEFAULT_SECRETS_PATH,
    OPENROUTER_REFERER,
    OPENROUTER_TITLE,
    IntelCache,
    IntelResult,
    OpenRouterClient,
    SingleflightGroup,
    compute_cache_key,
    openrouter_pricing_info,
    redact_egress_text,
    resolve_openrouter_key,
    save_openrouter_key,
)
from fractalpus.intel.provider_router import (
    QUALITY_FAILURE,
    TRANSPORT_402,
    TRANSPORT_429,
    TRANSPORT_AUTH,
    TRANSPORT_TRANSIENT,
    ProviderHealthTracker,
    TransportClassification,
    classify_transport_outcome,
    parse_retry_after,
    select_provider_route,
)
from fractalpus.intel.triad import CognitiveTriad, TriadReceipt

__all__ = [
    "CognitiveTriad",
    "DEFAULT_BUDGET_REL_PATH",
    "DEFAULT_CACHE_REL_PATH",
    "DEFAULT_SECRETS_PATH",
    "IntelCache",
    "IntelResult",
    "OPENROUTER_REFERER",
    "OPENROUTER_TITLE",
    "OpenRouterClient",
    "ProviderHealthTracker",
    "QUALITY_FAILURE",
    "SingleflightGroup",
    "TRANSPORT_402",
    "TRANSPORT_429",
    "TRANSPORT_AUTH",
    "TRANSPORT_TRANSIENT",
    "TransportClassification",
    "TriadReceipt",
    "classify_transport_outcome",
    "compute_cache_key",
    "openrouter_pricing_info",
    "parse_retry_after",
    "redact_egress_text",
    "resolve_openrouter_key",
    "save_openrouter_key",
    "select_provider_route",
]
