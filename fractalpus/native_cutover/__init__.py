"""Public interface for Fractalpus Blood-native 3-OS default-on cutover."""

from __future__ import annotations

import os

from fractalpus.native_cutover.binary_selftest import (
    BinarySelftestResult,
    compute_file_sha384,
    is_executable_file,
    run_native_binary_selftest,
)
from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.dispatcher import (
    DispatchResult,
    NativeHotPathDispatcher,
)
from fractalpus.native_cutover.harness_drift_healer import (
    DriftDetectionReport,
    HarnessDriftItem,
    HealReport,
    default_canonical_mcp_entry,
    detect_harness_drift,
    heal_harness_drift,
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
from fractalpus.native_cutover.policy import (
    DEFAULT_OPT_OUT_TRUTHY,
    EXIT_NOT_YET_LINKED,
    NATIVE_BIN_ENV,
    NATIVE_DISABLE_ENV,
    NATIVE_FIRST_ENV,
    NativeGateDecision,
    NativeProcessOutcome,
    classify_native_dispatch_effect,
    classify_native_process_outcome,
    evaluate_native_dispatch_gate,
    is_native_blood_disabled,
    is_native_first_enabled,
)

NATIVE_CUTOVER_SURFACE_EVENTS: dict[str, dict[str, str]] = {
    "binary_selftest": {
        "surface": "session_start",
        "event": "native_cutover.binary_selftest.verified",
    },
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

def selftest_native_binary(
    binary_path: str | os.PathLike[str],
    expected_sha384: str | None = None,
    expected_version: str | None = None,
) -> BinarySelftestResult:
    """Run the native binary self-test and CNSA 2.0 SHA-384 verification."""
    return run_native_binary_selftest(
        binary_path,
        expected_sha384=expected_sha384,
        expected_version=expected_version,
    )


__all__ = (
    "ALL_NATIVE_TARGETS",
    "DEFAULT_E_VALUE_THRESHOLD",
    "DEFAULT_OPT_OUT_TRUTHY",
    "DOMAIN_SUBCOMMAND_MAP",
    "EXIT_NOT_YET_LINKED",
    "MAIN_RELEASE_SHA256SUMS_FILENAME",
    "MANIFEST_FILENAME",
    "MIN_EXPECTED_VECTORS",
    "NATIVE_BIN_ENV",
    "NATIVE_CUTOVER_SURFACE_EVENTS",
    "NATIVE_DISABLE_ENV",
    "NATIVE_FIRST_ENV",
    "NATIVE_TARGETS",
    "SCHEMA_VERSION",
    "SHA256SUMS_FILENAME",
    "SUPPORTED_PLATFORMS",
    "UNIFIED_BINARY_TARGET",
    "UNIFIED_CRATE_DOMAINS",
    "UNIFIED_MANIFEST_FILENAME",
    "AbiPreflightResult",
    "BinarySelftestResult",
    "BinaryVerificationResult",
    "CircuitState",
    "CutoverGateSummary",
    "DispatchResult",
    "DriftDetectionReport",
    "HarnessDriftItem",
    "HealReport",
    "HooksRewriteResult",
    "InstallResult",
    "NativeBinaryInstaller",
    "NativeCircuitBreaker",
    "NativeCutoverManager",
    "NativeGateDecision",
    "NativeHotPathDispatcher",
    "NativeProcessOutcome",
    "OracleCutoverGate",
    "TargetGateReport",
    "build_domain_argv",
    "build_release_manifest",
    "canonical_domain_subcommand",
    "check_host_abi_preflight",
    "classify_native_dispatch_effect",
    "classify_native_process_outcome",
    "compute_file_sha384",
    "default_canonical_mcp_entry",
    "detect_harness_drift",
    "detect_hooks_mode",
    "evaluate_native_dispatch_gate",
    "heal_harness_drift",
    "is_executable_file",
    "is_native_blood_disabled",
    "is_native_first_enabled",
    "is_unified_native_binary",
    "record_native_invocation",
    "rewrite_hooks_json",
    "run_native_binary_selftest",
    "selftest_native_binary",
    "summarize_native_ledger",
    "validate_oracle_target_report",
    "verify_manifest_directory",
)
