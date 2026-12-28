"""Doctor cell reporting honest 3-tier Mojo SovereignKernelABI provenance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._common import _make_check


def _check_sovereign_mojo_provenance(repo_root: Path, _ctx: dict[str, Any]) -> dict[str, Any]:
    """Read-only check verifying honest 3-tier provenance for ``SovereignKernelBridge``."""
    from fractalpus.sovereign.mojo_kernel_bridge import (
        DEFAULT_PROVENANCE_LOG_RELPATH,
        SovereignKernelBridge,
    )

    bridge = SovereignKernelBridge()
    probe = bridge.probe_environment(emit_telemetry=False)
    evidence: dict[str, Any] = {
        "tier": probe.tier,
        "active_engine": probe.active_engine,
        "hardware_accelerated": probe.hardware_accelerated,
        "native_cdll_verified": probe.native_cdll_verified,
        "fallback_reason": probe.fallback_reason,
        "mojo_on_path": probe.mojo_on_path,
        "pixi_on_path": probe.pixi_on_path,
        "loaded_library_path": probe.loaded_library_path,
        "loaded_abi_version": probe.loaded_abi_version,
        "capabilities_mask": probe.capabilities_mask,
        "provenance_log_path": str(repo_root / DEFAULT_PROVENANCE_LOG_RELPATH),
    }

    if probe.hardware_accelerated and not (
        probe.active_engine == "mojo_cabi" and probe.native_cdll_verified
    ):
        return _make_check(
            "sovereign.mojo_provenance",
            severity="ERROR",
            status="error",
            symptom="Mojo probe claimed hardware_accelerated=True without verified native CDLL.",
            root_cause="Honesty invariant violated in MojoEnvironmentProbe.",
            evidence=evidence,
            remediation="Ensure hardware_accelerated is True only when active_engine=='mojo_cabi' and native_cdll_verified is True.",
        )

    if probe.active_engine != "mojo_cabi" and not (
        isinstance(probe.fallback_reason, str) and probe.fallback_reason.strip()
    ):
        return _make_check(
            "sovereign.mojo_provenance",
            severity="ERROR",
            status="error",
            symptom=f"Mojo probe fell back to {probe.active_engine!r} without fallback_reason.",
            root_cause="Missing fallback provenance telemetry on non-native host.",
            evidence=evidence,
            remediation="Emit a non-empty fallback_reason whenever active_engine != 'mojo_cabi'.",
        )

    symptom = (
        "Verified native mojo_cabi shared library active."
        if probe.hardware_accelerated
        else f"Honest fallback active: tier={probe.tier} (hardware_accelerated=False)."
    )
    return _make_check(
        "sovereign.mojo_provenance",
        severity="INFO",
        status="ok",
        symptom=symptom,
        root_cause=probe.fallback_reason or "",
        evidence=evidence,
        remediation="No action required on non-Mojo hosts; build libfp_mojo_kernel to enable mojo_cabi.",
    )


CELL_CHECKS = {
    "sovereign.mojo_provenance": _check_sovereign_mojo_provenance,
}
