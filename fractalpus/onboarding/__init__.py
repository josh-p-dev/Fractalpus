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
from .living_arch_map import (
    DEFAULT_ARCH_MAP_REL,
    ArchitectureCheckResult,
    ArchitectureMap,
    ArchitectureWriteResult,
    DependencyEdge,
    ModuleInfo,
    check_living_architecture_map,
    render_living_architecture_md,
    scan_repo_architecture,
    write_living_architecture_map,
)
from .starter_config import (
    STARTER_CONFIG_TOP_LEVEL_KEYS,
    build_starter_config,
    render_starter_config,
    write_starter_config,
)
from .zero_to_swarm_wizard import (
    API_KEY_ENV_VARS,
    QuickstartResult,
    check_api_key_presence,
    detect_github_repo,
    format_quickstart_summary,
    run_zero_to_swarm_wizard,
)

__all__ = [
    "API_KEY_ENV_VARS",
    "CONSENT_STATES",
    "DEFAULT_ARCH_MAP_REL",
    "ORGAN_IDS",
    "SCHEMA_VERSION",
    "STARTER_CONFIG_TOP_LEVEL_KEYS",
    "SUPPORTED_HARNESSES",
    "USER_CONFIG_SECTION",
    "ArchitectureCheckResult",
    "ArchitectureMap",
    "ArchitectureWriteResult",
    "ConsentDecision",
    "ConsentPromptPayloadV1",
    "Day0ConsentReceiptV1",
    "DependencyEdge",
    "ModuleInfo",
    "OrganDescriptor",
    "OrganDiscoveryStatus",
    "QuickstartResult",
    "build_starter_config",
    "check_api_key_presence",
    "check_living_architecture_map",
    "default_user_config_path",
    "detect_github_repo",
    "discover_organs",
    "evaluate_session_start_consent",
    "format_quickstart_summary",
    "is_non_interactive_env",
    "load_consent_decisions",
    "record_consent_decision",
    "record_consent_decisions",
    "render_living_architecture_md",
    "render_starter_config",
    "run_day0_consent_discovery",
    "run_zero_to_swarm_wizard",
    "scan_repo_architecture",
    "write_living_architecture_map",
    "write_starter_config",
]
