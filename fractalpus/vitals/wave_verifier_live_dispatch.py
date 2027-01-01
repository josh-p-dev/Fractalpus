"""Live dispatch runner for Wave 18-19 verifiers (GM-3 #9145).

Provides a genuine callable dispatch registry that invokes the real verifier
functions across the owned Wave 18-19 modules and emits structured
JSON-serializable receipts with UTC timestamps and explicit error isolation.

No invented concurrency caps, no ETA displays, and atomic JSON writes via
``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SCHEMA_VERSION: str = "gm3.wave_verifier_live_dispatch.v1"


@dataclass(frozen=True)
class VerifierSpec:
    """Registered live verifier invocation specification."""

    name: str
    group: str
    fn: Callable[[Mapping[str, Any]], Any]
    description: str = ""


@dataclass(frozen=True)
class VerifierReceipt:
    """Structured receipt for a single verifier invocation."""

    name: str
    group: str
    status: str
    elapsed_ms: float
    timestamp_utc: str
    error_type: str | None = None
    error_message: str | None = None
    result: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "group": self.group,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "timestamp_utc": self.timestamp_utc,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "result": self.result,
        }


@dataclass(frozen=True)
class WaveVerifierBatchReceipt:
    """Aggregated receipt for a wave verifier dispatch batch."""

    schema_version: str
    status: str
    total: int
    passed: int
    failed: int
    elapsed_ms: float
    timestamp_utc: str
    receipts: tuple[VerifierReceipt, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "elapsed_ms": self.elapsed_ms,
            "timestamp_utc": self.timestamp_utc,
            "receipts": [r.to_dict() for r in self.receipts],
        }

    def write_json(self, output_path: str | Path) -> Path:
        target = Path(output_path)
        atomic_write_json(target, self.to_dict())
        return target


def _to_json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(v) for v in value]
    return repr(value)


def _run_spec_code_drift(ctx: Mapping[str, Any]) -> dict[str, Any]:
    from fractalpus.memory_cells.spec_code_drift_detector import (
        verify_spec_and_memory_sync,
    )

    issues = ctx.get("issues", ())
    sync_records = ctx.get("sync_records", ())
    repo_root_or_paths = ctx.get("repo_root_or_paths", ())
    drift_reports, sync_report = verify_spec_and_memory_sync(
        issues,
        sync_records,
        repo_root_or_paths,
    )
    return {
        "drift_count": len(drift_reports),
        "drifted_issues": sum(1 for r in drift_reports if r.drifted),
        "sync_report": _to_json_safe(sync_report),
    }


def _run_artifact_retention_dr(ctx: Mapping[str, Any]) -> dict[str, Any]:
    from fractalpus.autopilot.artifact_retention_compactor import (
        ArtifactRetentionPolicy,
        run_retention_and_dr_verification,
    )

    root_path = ctx.get("retention_root")
    if root_path is None:
        raise ValueError("retention_root is required for artifact_retention_dr")
    policy = ctx.get("retention_policy")
    if not isinstance(policy, ArtifactRetentionPolicy):
        policy = ArtifactRetentionPolicy(dry_run=True)
    compaction, dr_receipt = run_retention_and_dr_verification(
        root_path,
        policy,
        workspaces=ctx.get("workspaces"),
        staging_root=ctx.get("staging_root"),
        snapshot_id=ctx.get("snapshot_id"),
    )
    return {
        "compaction": _to_json_safe(compaction),
        "dr_receipt": _to_json_safe(dr_receipt),
    }


def _run_canon_law1_bypass_and_latency(ctx: Mapping[str, Any]) -> dict[str, Any]:
    from fractalpus.ghost_hands.canon_law1_bypass_audit import (
        audit_studio_workflow,
    )

    actions = ctx.get("actions", ())
    report = audit_studio_workflow(
        actions,
        receipt=ctx.get("purity_receipt"),
        latency_samples=ctx.get("latency_samples"),
        p95_threshold_ms=ctx.get("p95_threshold_ms"),
        p99_threshold_ms=ctx.get("p99_threshold_ms"),
        required_os=ctx.get("required_os", ("windows", "macos", "linux")),
    )
    return report.to_dict()


def _run_portfolio_rollup_certifier(ctx: Mapping[str, Any]) -> dict[str, Any]:
    from fractalpus.board_cells.portfolio_rollup_certifier import (
        certify_mega_epic_rollup,
    )

    mega_epic_id = str(ctx.get("mega_epic_id", "unknown"))
    epics = ctx.get("epics", ())
    receipt = certify_mega_epic_rollup(
        mega_epic_id,
        epics,
        title=str(ctx.get("mega_epic_title", "")),
        disjointness_report=ctx.get("disjointness_report"),
    )
    return receipt.to_dict()


def _run_callsite_wiring_honesty(ctx: Mapping[str, Any]) -> dict[str, Any]:
    from fractalpus.vitals.callsite_wiring_honesty_gate import (
        audit_callsite_wiring_honesty,
    )

    target = ctx.get("callsite_target", Path(__file__))
    report = audit_callsite_wiring_honesty(
        target,
        target_symbols=ctx.get("callsite_target_symbols"),
        module_prefixes=ctx.get("callsite_module_prefixes"),
        path_label=str(ctx.get("callsite_path_label", "")),
    )
    return report.to_dict()


def build_callsite_honesty_verifier_spec() -> VerifierSpec:
    """Return the GP-3 (#9164) call-site wiring honesty verifier specification."""
    return VerifierSpec(
        name="callsite_wiring_honesty",
        group="vitals",
        fn=_run_callsite_wiring_honesty,
        description="AST gate verifying tracked imports have genuine live ast.Call invocation sites.",
    )


def build_default_wave_verifier_registry() -> tuple[VerifierSpec, ...]:
    """Return the default registry of genuine Wave 18-19 live verifiers."""
    return (
        VerifierSpec(
            name="spec_code_drift",
            group="memory_cells",
            fn=_run_spec_code_drift,
            description="Spec-to-code drift detection paired with living-issue sync verification.",
        ),
        VerifierSpec(
            name="artifact_retention_dr",
            group="autopilot",
            fn=_run_artifact_retention_dr,
            description="Artifact retention compaction paired with SHA-384 DR snapshot verification.",
        ),
        VerifierSpec(
            name="canon_law1_bypass_and_latency",
            group="ghost_hands",
            fn=_run_canon_law1_bypass_and_latency,
            description="Canon Law 1 hollowing-bypass audit with integrated latency crucible.",
        ),
        VerifierSpec(
            name="portfolio_rollup_certifier",
            group="board_cells",
            fn=_run_portfolio_rollup_certifier,
            description="Fail-closed mega-epic portfolio rollup certification.",
        ),
    )


def dispatch_wave_verifiers(
    registry: Sequence[VerifierSpec] | None = None,
    *,
    names: Sequence[str] | None = None,
    group: str | None = None,
    context: Mapping[str, Any] | None = None,
    output_path: str | Path | None = None,
    include_callsite_honesty: bool = False,
) -> WaveVerifierBatchReceipt:
    """Invoke selected verifiers with isolated error reporting and UTC receipts."""
    specs = tuple(registry) if registry is not None else build_default_wave_verifier_registry()
    if include_callsite_honesty and not any(s.name == "callsite_wiring_honesty" for s in specs):
        specs = (*specs, build_callsite_honesty_verifier_spec())
    if names is not None:
        wanted = set(names)
        specs = tuple(s for s in specs if s.name in wanted)
    if group is not None:
        specs = tuple(s for s in specs if s.group == group)

    ctx: Mapping[str, Any] = context if context is not None else {}
    batch_start = time.perf_counter()
    receipts: list[VerifierReceipt] = []

    for spec in specs:
        t0 = time.perf_counter()
        ts = datetime.now(timezone.utc).isoformat()
        try:
            raw_result = spec.fn(ctx)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            receipts.append(
                VerifierReceipt(
                    name=spec.name,
                    group=spec.group,
                    status="ok",
                    elapsed_ms=elapsed_ms,
                    timestamp_utc=ts,
                    result=_to_json_safe(raw_result),
                )
            )
        except Exception as exc:  # noqa: BLE001 - intentional failure isolation per verifier
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            receipts.append(
                VerifierReceipt(
                    name=spec.name,
                    group=spec.group,
                    status="error",
                    elapsed_ms=elapsed_ms,
                    timestamp_utc=ts,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    result=None,
                )
            )

    total = len(receipts)
    passed = sum(1 for r in receipts if r.status == "ok")
    failed = total - passed
    if failed == 0:
        status = "ok"
    elif passed == 0:
        status = "error"
    else:
        status = "partial"

    batch_receipt = WaveVerifierBatchReceipt(
        schema_version=SCHEMA_VERSION,
        status=status,
        total=total,
        passed=passed,
        failed=failed,
        elapsed_ms=round((time.perf_counter() - batch_start) * 1000.0, 3),
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        receipts=tuple(receipts),
    )
    if output_path is not None:
        batch_receipt.write_json(output_path)
    return batch_receipt


__all__ = [
    "SCHEMA_VERSION",
    "VerifierReceipt",
    "VerifierSpec",
    "WaveVerifierBatchReceipt",
    "build_callsite_honesty_verifier_spec",
    "build_default_wave_verifier_registry",
    "dispatch_wave_verifiers",
]
