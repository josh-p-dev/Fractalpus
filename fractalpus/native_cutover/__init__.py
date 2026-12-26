"""Public interface for Fractalpus Blood-native 3-OS default-on cutover."""

from __future__ import annotations

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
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
    MANIFEST_FILENAME,
    NATIVE_TARGETS,
    SCHEMA_VERSION,
    SHA256SUMS_FILENAME,
    SUPPORTED_PLATFORMS,
    AbiPreflightResult,
    BinaryVerificationResult,
    build_release_manifest,
    check_host_abi_preflight,
    verify_manifest_directory,
)
from fractalpus.native_cutover.oracle_gate import (
    DEFAULT_E_VALUE_THRESHOLD,
    CutoverGateSummary,
    OracleCutoverGate,
    TargetGateReport,
)

__all__ = (
    "SCHEMA_VERSION",
    "NATIVE_TARGETS",
    "SUPPORTED_PLATFORMS",
    "SHA256SUMS_FILENAME",
    "MANIFEST_FILENAME",
    "DEFAULT_E_VALUE_THRESHOLD",
    "CircuitState",
    "CutoverGateSummary",
    "TargetGateReport",
    "InstallResult",
    "HooksRewriteResult",
    "BinaryVerificationResult",
    "AbiPreflightResult",
    "NativeCutoverManager",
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
)
