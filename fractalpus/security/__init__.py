"""Security gates for Fractalpus intake and pull-request origin verification."""

from __future__ import annotations

import importlib
from typing import Any

from fractalpus.security.prompt_injection_firewall import (
    DEFAULT_MAX_SUMMARY_CHARS,
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    TRUST_TIER_SOLE_FOUNDER,
    TRUST_TIER_UNTRUSTED,
    FirewallDetection,
    SanitizationResult,
    classify_author_trust,
    inspect_and_sanitize,
    is_sole_founder,
    sanitize_external_text,
)

__all__ = [
    "DEFAULT_MAX_SUMMARY_CHARS",
    "SOLE_FOUNDER_ASSOCIATION",
    "SOLE_FOUNDER_LOGIN",
    "TRUST_TIER_SOLE_FOUNDER",
    "TRUST_TIER_UNTRUSTED",
    "FirewallDetection",
    "SanitizationResult",
    "classify_author_trust",
    "inspect_and_sanitize",
    "is_sole_founder",
    "sanitize_external_text",
]


def __getattr__(name: str) -> Any:
    if name == "pr_origin_gate":
        return importlib.import_module("fractalpus.security.pr_origin_gate")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
