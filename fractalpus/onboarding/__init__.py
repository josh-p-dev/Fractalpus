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
    Day0ConsentReceiptV1,
    OrganDescriptor,
    OrganDiscoveryStatus,
    default_user_config_path,
    discover_organs,
    evaluate_session_start_consent,
    is_non_interactive_env,
    load_consent_decisions,
    record_consent_decision,
    record_consent_decisions,
    run_day0_consent_discovery,
)
from .starter_config import (
    STARTER_CONFIG_TOP_LEVEL_KEYS,
    build_starter_config,
    render_starter_config,
    write_starter_config,
)

__all__ = [
    "CONSENT_STATES",
    "ORGAN_IDS",
    "SCHEMA_VERSION",
    "STARTER_CONFIG_TOP_LEVEL_KEYS",
    "SUPPORTED_HARNESSES",
    "USER_CONFIG_SECTION",
    "ConsentDecision",
    "ConsentPromptPayloadV1",
    "Day0ConsentReceiptV1",
    "OrganDescriptor",
    "OrganDiscoveryStatus",
    "build_starter_config",
    "default_user_config_path",
    "discover_organs",
    "evaluate_session_start_consent",
    "is_non_interactive_env",
    "load_consent_decisions",
    "record_consent_decision",
    "record_consent_decisions",
    "render_starter_config",
    "run_day0_consent_discovery",
    "write_starter_config",
]
