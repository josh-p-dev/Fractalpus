"""Public interface for Fractalpus Blood-native 3-OS default-on cutover."""

from __future__ import annotations

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.dispatcher import (
    DispatchResult,
    NativeHotPathDispatcher,
)
from fractalpus.native_cutover.hooks_rewriter import (
    HooksRewriteResult,
    detect_hooks_mode,
    rewrite_hooks_json,
)
from fractalpus.native_cutover.installer import (
    InstallResult,
    NativeBinaryInstaller,
)
from fractalpus.native_cutover.ledger import (
    record_native_invocation,
    summarize_native_ledger,
)
from fractalpus.native_cutover.manager import NativeCutoverManager
from fractalpus.native_cutover.manifest import (
    ALL_NATIVE_TARGETS,
    DOMAIN_SUBCOMMAND_MAP,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    MIN_EXPECTED_VECTORS,
    NATIVE_TARGETS,
    SCHEMA_VERSION,
    SHA256SUMS_FILENAME,
    SUPPORTED_PLATFORMS,
    UNIFIED_BINARY_TARGET,
    UNIFIED_CRATE_DOMAINS,
    UNIFIED_MANIFEST_FILENAME,
    AbiPreflightResult,
    BinaryVerificationResult,
    build_domain_argv,
    build_release_manifest,
    canonical_domain_subcommand,
    check_host_abi_preflight,
    is_unified_native_binary,
    validate_oracle_target_report,
    verify_manifest_directory,
)
from fractalpus.native_cutover.oracle_gate import (
    DEFAULT_E_VALUE_THRESHOLD,
    CutoverGateSummary,
    OracleCutoverGate,
    TargetGateReport,
)

NATIVE_CUTOVER_SURFACE_EVENTS: dict[str, dict[str, str]] = {
    "circuit_breaker": {
        "surface": "bus_pre_dispatch",
        "event": "native_cutover.circuit_breaker.state_transition",
    },
    "dispatcher": {
        "surface": "bus_pre_dispatch",
        "event": "native_hot_path_dispatch_verified",
    },
    "hooks_rewriter": {
        "surface": "session_start",
        "event": "hooks_config_rewrite_applied",
    },
    "installer": {
        "surface": "session_start",
        "event": "native_cutover.installer.verified",
    },
    "ledger": {
        "surface": "session_start",
        "event": "native_cutover_ledger_summarized",
    },
    "manager": {
        "surface": "session_start",
        "event": "native_cutover.manager.session_start.default_on_cutover_verified",
    },
}

__all__ = (
    "SCHEMA_VERSION",
    "NATIVE_CUTOVER_SURFACE_EVENTS",
    "NATIVE_TARGETS",
    "UNIFIED_BINARY_TARGET",
    "ALL_NATIVE_TARGETS",
    "UNIFIED_CRATE_DOMAINS",
    "SUPPORTED_PLATFORMS",
    "SHA256SUMS_FILENAME",
    "MAIN_RELEASE_SHA256SUMS_FILENAME",
    "MANIFEST_FILENAME",
    "UNIFIED_MANIFEST_FILENAME",
    "DOMAIN_SUBCOMMAND_MAP",
    "MIN_EXPECTED_VECTORS",
    "DEFAULT_E_VALUE_THRESHOLD",
    "CircuitState",
    "CutoverGateSummary",
    "TargetGateReport",
    "DispatchResult",
    "InstallResult",
    "HooksRewriteResult",
    "BinaryVerificationResult",
    "AbiPreflightResult",
    "NativeCutoverManager",
    "NativeHotPathDispatcher",
    "OracleCutoverGate",
    "NativeBinaryInstaller",
    "NativeCircuitBreaker",
    "rewrite_hooks_json",
    "detect_hooks_mode",
    "record_native_invocation",
    "summarize_native_ledger",
    "build_release_manifest",
    "verify_manifest_directory",
    "check_host_abi_preflight",
    "is_unified_native_binary",
    "canonical_domain_subcommand",
    "build_domain_argv",
    "validate_oracle_target_report",
)
