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
    openrouter_pricing_info,
    redact_egress_text,
    resolve_openrouter_key,
    save_openrouter_key,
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
    "TriadReceipt",
    "openrouter_pricing_info",
    "redact_egress_text",
    "resolve_openrouter_key",
    "save_openrouter_key",
]
