"""Universal consent-first disabled-organ discovery and activation package.

Exposes a lightweight, zero-network, pure-stdlib SessionStart entrypoint
(``evaluate_session_start_consent``) suitable for one-line wiring across
Antigravity, Codex, and Claude Code without dirtying target repositories.
"""

from __future__ import annotations

from .consent_discovery import (
    CONSENT_STATES,
    ORGAN_IDS,
    SCHEMA_VERSION,
    SUPPORTED_HARNESSES,
    USER_CONFIG_SECTION,
    ConsentDecision,
    ConsentPromptPayloadV1,
    OrganDescriptor,
    OrganDiscoveryStatus,
    default_user_config_path,
    discover_organs,
    evaluate_session_start_consent,
    load_consent_decisions,
    record_consent_decision,
    record_consent_decisions,
)

__all__ = [
    "CONSENT_STATES",
    "ORGAN_IDS",
    "SCHEMA_VERSION",
    "SUPPORTED_HARNESSES",
    "USER_CONFIG_SECTION",
    "ConsentDecision",
    "ConsentPromptPayloadV1",
    "OrganDescriptor",
    "OrganDiscoveryStatus",
    "default_user_config_path",
    "discover_organs",
    "evaluate_session_start_consent",
    "load_consent_decisions",
    "record_consent_decision",
    "record_consent_decisions",
]
