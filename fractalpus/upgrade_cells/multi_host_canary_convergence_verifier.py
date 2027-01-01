# cli-only-intentional: reason=multi-host enrolled-fleet canary convergence verifier invoked via fleet-upgrade-verify CLI expiry=2027-06-30
"""Multi-Host Enrolled Fleet Canary Convergence & Drift-Heal Verifier (GV-3 #9212).

Pure ``fractalpus.*`` and stdlib module (wheel/site-packages safe; zero
``scripts.*`` imports, zero invented concurrency caps, zero ETA displays).

Verifies enrolled-fleet canary upgrade convergence across heterogeneous OS
hosts (``win32``, ``darwin``, ``linux``) by reusing
``fractalpus.upgrade_cells.enrolled_fleet_canary``:

1. Normalizes and validates OS platform identifiers.
2. Runs ``run_enrolled_fleet_canary(..., dry_run=True)`` per host (or validates
   a pre-captured canary report for deterministic offline/CI multi-OS checks).
3. Enforces a strict rollout halt gate: if ANY single OS canary fails or any
   required OS platform is missing, ``promotion_allowed=False`` and
   ``rollout_halted=True`` with zero partial cross-OS promotion.
4. Builds a deterministic ``drift_heal_plan`` for every drifted host/finding.
5. Verifies post-heal convergence via ``verify_drift_heal_convergence(...)``.
6. Seals every convergence and drift-heal receipt with a deterministic
   ``SHA-384`` hex digest over canonical JSON.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.enrolled_fleet_canary import (
    EXPECTED_COMPACT_THRESHOLD,
    EXPECTED_WARN_THRESHOLD,
    run_enrolled_fleet_canary,
)
from fractalpus.upgrade_cells.fleet_upgrade_convergence import normalize_version

CONVERGENCE_SCHEMA_VERSION = "multi_host_canary_convergence.v1"
DRIFT_HEAL_SCHEMA_VERSION = "multi_host_canary_drift_heal.v1"
SUPPORTED_OS_PLATFORMS: tuple[str, ...] = ("win32", "darwin", "linux")

_OS_ALIASES: dict[str, str] = {
    "win32": "win32",
    "windows": "win32",
    "win": "win32",
    "darwin": "darwin",
    "macos": "darwin",
    "osx": "darwin",
    "mac": "darwin",
    "linux": "linux",
}

_HEAL_ACTION_BY_CODE: dict[str, tuple[str, str]] = {
    "lockfile_version_drift": (
        "sync_lockfile_version",
        "Re-run canary audit and confirm lockfile version equals target_version.",
    ),
    "lockfile_missing": (
        "sync_lockfile_version",
        "Create .ops/fractalpus.lock.json at target_version and re-run canary audit.",
    ),
    "lockfile_corrupt": (
        "repair_lockfile_schema",
        "Rewrite valid JSON in .ops/fractalpus.lock.json with schema_version and target_version.",
    ),
    "lockfile_schema_missing": (
        "repair_lockfile_schema",
        "Add non-empty schema_version to .ops/fractalpus.lock.json and re-run canary audit.",
    ),
    "thresholds_drift": (
        "restore_context_thresholds",
        (
            f"Restore warn/compact thresholds to "
            f"{EXPECTED_WARN_THRESHOLD}/{EXPECTED_COMPACT_THRESHOLD} in .ops/fractalpus.json."
        ),
    ),
    "thresholds_missing": (
        "restore_context_thresholds",
        (
            f"Set warn/compact thresholds to "
            f"{EXPECTED_WARN_THRESHOLD}/{EXPECTED_COMPACT_THRESHOLD} in .ops/fractalpus.json."
        ),
    ),
    "thresholds_malformed": (
        "repair_malformed_config",
        "Repair malformed JSON in .ops/fractalpus.json and re-run canary audit.",
    ),
    "shadow_binary_detected": (
        "remove_shadow_binary",
        "Remove disguised native shadow binary and re-run canary audit.",
    ),
    "repo_missing": (
        "re_enroll_missing_repo",
        "Restore repository directory or update fleet enrollment registry, then re-run canary.",
    ),
    "host_canary_failed": (
        "investigate_host_canary_failure",
        "Inspect host canary errors and re-run canary audit until clean.",
    ),
    "missing_required_os": (
        "enroll_required_os_canary",
        "Provide a canary spec or report for the missing OS platform and re-run verification.",
    ),
}

_DRIFT_FINDING_CODES: frozenset[str] = frozenset(
    {
        "lockfile_version_drift",
        "lockfile_missing",
        "lockfile_corrupt",
        "lockfile_schema_missing",
        "thresholds_drift",
        "thresholds_missing",
        "thresholds_malformed",
        "shadow_binary_detected",
        "repo_missing",
        "host_canary_failed",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_os_platform(os_platform: str) -> str:
    """Normalize a host OS identifier to ``win32``, ``darwin``, or ``linux``."""
    if not isinstance(os_platform, str):
        raise TypeError(f"Unsupported os_platform: {os_platform!r}")
    key = os_platform.strip().lower()
    canonical = _OS_ALIASES.get(key)
    if canonical is None:
        supported = ", ".join(SUPPORTED_OS_PLATFORMS)
        raise ValueError(
            f"Unsupported os_platform {os_platform!r}; expected one of: {supported}"
        )
    return canonical


@dataclass(frozen=True)
class HostCanarySpec:
    """Input specification for a single OS host canary audit."""

    host_id: str
    os_platform: str
    repos: tuple[str, ...] = field(default_factory=tuple)
    home_dir: str | None = None
    canary_report: dict[str, Any] | None = None

    def normalized_os(self) -> str:
        return normalize_os_platform(self.os_platform)


def _coerce_host_spec(raw: HostCanarySpec | Mapping[str, Any]) -> HostCanarySpec:
    if isinstance(raw, HostCanarySpec):
        return HostCanarySpec(
            host_id=str(raw.host_id).strip(),
            os_platform=normalize_os_platform(raw.os_platform),
            repos=tuple(str(r) for r in raw.repos),
            home_dir=str(raw.home_dir) if raw.home_dir is not None else None,
            canary_report=dict(raw.canary_report) if raw.canary_report is not None else None,
        )
    if isinstance(raw, Mapping):
        repos_raw = raw.get("repos") or ()
        home_raw = raw.get("home_dir")
        report_raw = raw.get("canary_report")
        return HostCanarySpec(
            host_id=str(raw.get("host_id", "")).strip(),
            os_platform=normalize_os_platform(str(raw.get("os_platform", ""))),
            repos=tuple(str(r) for r in repos_raw),
            home_dir=str(home_raw) if home_raw is not None else None,
            canary_report=dict(report_raw) if isinstance(report_raw, Mapping) else None,
        )
    raise TypeError(f"Expected HostCanarySpec or mapping, got {type(raw).__name__}")


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_receipt_sha384(receipt: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-384 hex digest over receipt payload excluding volatile fields."""
    digest_payload = {
        key: value
        for key, value in receipt.items()
        if key not in {"sha384", "checked_at"}
    }
    return hashlib.sha384(_canonical_json(digest_payload).encode("utf-8")).hexdigest()


def verify_convergence_receipt(receipt: Mapping[str, Any]) -> bool:
    """Verify integrity of a convergence or drift-heal receipt via SHA-384."""
    if not isinstance(receipt, Mapping):
        return False
    expected = receipt.get("sha384")
    if not isinstance(expected, str) or len(expected) != 96:
        return False
    actual = compute_receipt_sha384(receipt)
    return hashlib.sha384(actual.encode("utf-8")).digest() == hashlib.sha384(
        expected.encode("utf-8")
    ).digest()


def _build_heal_step(
    *,
    host_id: str,
    os_platform: str,
    target_version: str,
    finding: Mapping[str, Any],
) -> dict[str, Any]:
    code = str(finding.get("code") or "host_canary_failed")
    repo = str(finding.get("repo") or "")
    action, verification = _HEAL_ACTION_BY_CODE.get(
        code,
        (
            "investigate_host_canary_failure",
            "Resolve the finding and re-run multi-host canary convergence verification.",
        ),
    )
    return {
        "host_id": host_id,
        "os_platform": os_platform,
        "repo": repo,
        "finding_code": code,
        "action": action,
        "target_version": target_version,
        "verification": verification,
    }


def _evaluate_host(
    spec: HostCanarySpec,
    norm_target: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if spec.canary_report is not None:
        report = dict(spec.canary_report)
    else:
        report = run_enrolled_fleet_canary(
            repos=[Path(r) for r in spec.repos],
            target_version=norm_target,
            home_dir=Path(spec.home_dir) if spec.home_dir is not None else None,
            dry_run=True,
        )

    raw_findings = report.get("findings") or []
    findings: list[dict[str, Any]] = [
        dict(item) for item in raw_findings if isinstance(item, Mapping)
    ]

    report_target = report.get("target_version")
    target_mismatch = False
    if isinstance(report_target, str) and report_target.strip():
        target_mismatch = normalize_version(report_target) != norm_target
        if target_mismatch:
            findings.append(
                {
                    "repo": "",
                    "code": "lockfile_version_drift",
                    "severity": "error",
                    "message": (
                        f"Host canary report target_version mismatch: "
                        f"got {report_target!r}, expected {norm_target!r}"
                    ),
                    "actual_version": report_target,
                    "expected_version": norm_target,
                }
            )

    report_ok = bool(report.get("ok", False))
    if not report_ok and not findings:
        findings.append(
            {
                "repo": "",
                "code": "host_canary_failed",
                "severity": "error",
                "message": f"Host canary failed without structured findings on {spec.host_id}",
            }
        )

    host_ok = report_ok and not findings and not target_mismatch
    drifted = any(str(item.get("code", "")) in _DRIFT_FINDING_CODES for item in findings)
    heal_steps = [
        _build_heal_step(
            host_id=spec.host_id,
            os_platform=spec.os_platform,
            target_version=norm_target,
            finding=item,
        )
        for item in findings
    ]

    host_result = {
        "host_id": spec.host_id,
        "os_platform": spec.os_platform,
        "ok": host_ok,
        "drifted": drifted,
        "fleet_size": int(report.get("fleet_size", len(report.get("repos") or ()))),
        "passed_count": int(report.get("passed_count", 0)),
        "failed_count": int(report.get("failed_count", 0)),
        "target_version": norm_target,
        "findings": findings,
    }
    return host_result, heal_steps


def verify_multi_host_canary_convergence(
    hosts: Sequence[HostCanarySpec | Mapping[str, Any]],
    target_version: str,
    *,
    required_os: Iterable[str] = SUPPORTED_OS_PLATFORMS,
    checked_at: str | None = None,
) -> dict[str, Any]:
    """Verify canary convergence across heterogeneous OS hosts with strict rollout halt gate."""
    norm_target = normalize_version(target_version)
    normalized_required_os = tuple(
        dict.fromkeys(normalize_os_platform(item) for item in required_os)
    )

    specs = [_coerce_host_spec(item) for item in hosts]
    for spec in specs:
        if not spec.host_id:
            raise ValueError("HostCanarySpec.host_id must be non-empty")

    host_results: list[dict[str, Any]] = []
    drift_heal_plan: list[dict[str, Any]] = []
    present_os: set[str] = set()
    failing_os: set[str] = set()
    failing_hosts: list[str] = []
    drifted_hosts: list[str] = []

    for spec in specs:
        present_os.add(spec.os_platform)
        host_result, heal_steps = _evaluate_host(spec, norm_target)
        host_results.append(host_result)
        drift_heal_plan.extend(heal_steps)
        if not host_result["ok"]:
            failing_os.add(spec.os_platform)
            failing_hosts.append(spec.host_id)
        if host_result["drifted"]:
            drifted_hosts.append(spec.host_id)

    missing_required_os = [
        os_name for os_name in normalized_required_os if os_name not in present_os
    ]
    for missing_os in missing_required_os:
        failing_os.add(missing_os)
        drift_heal_plan.append(
            _build_heal_step(
                host_id=f"missing:{missing_os}",
                os_platform=missing_os,
                target_version=norm_target,
                finding={
                    "repo": "",
                    "code": "missing_required_os",
                    "message": f"Required OS platform missing from canary set: {missing_os}",
                },
            )
        )

    sorted_failing_os = sorted(failing_os)
    sorted_failing_hosts = sorted(set(failing_hosts))
    sorted_drifted_hosts = sorted(set(drifted_hosts))
    all_ok = (
        bool(host_results)
        and not sorted_failing_os
        and not sorted_failing_hosts
        and not sorted_drifted_hosts
        and not missing_required_os
    )

    rollout_halted = not all_ok
    promotion_allowed = all_ok
    halted_reason: str | None = None
    if rollout_halted:
        parts: list[str] = []
        if sorted_failing_os:
            parts.append(f"failing_os={','.join(sorted_failing_os)}")
        if sorted_failing_hosts:
            parts.append(f"failing_hosts={','.join(sorted_failing_hosts)}")
        if missing_required_os:
            parts.append(f"missing_required_os={','.join(sorted(missing_required_os))}")
        halted_reason = "rollout halted: " + "; ".join(parts)

    receipt: dict[str, Any] = {
        "schema_version": CONVERGENCE_SCHEMA_VERSION,
        "ok": all_ok,
        "target_version": norm_target,
        "required_os": list(normalized_required_os),
        "present_os": sorted(present_os),
        "missing_required_os": sorted(missing_required_os),
        "failing_os_platforms": sorted_failing_os,
        "failing_hosts": sorted_failing_hosts,
        "drifted_hosts": sorted_drifted_hosts,
        "promotion_allowed": promotion_allowed,
        "rollout_halted": rollout_halted,
        "halted_reason": halted_reason,
        "host_count": len(host_results),
        "passed_host_count": sum(1 for item in host_results if item["ok"]),
        "failed_host_count": sum(1 for item in host_results if not item["ok"]),
        "hosts": host_results,
        "drift_heal_plan": drift_heal_plan,
        "checked_at": _utc_now_iso() if checked_at is None else str(checked_at),
    }
    receipt["sha384"] = compute_receipt_sha384(receipt)
    return receipt


def verify_drift_heal_convergence(
    pre_heal_receipt: Mapping[str, Any],
    post_heal_receipt: Mapping[str, Any],
    *,
    checked_at: str | None = None,
) -> dict[str, Any]:
    """Compare pre-heal and post-heal receipts to confirm every drifted host converged."""
    pre_valid = verify_convergence_receipt(pre_heal_receipt)
    post_valid = verify_convergence_receipt(post_heal_receipt)
    pre_drifted = sorted({str(h) for h in (pre_heal_receipt.get("drifted_hosts") or ())})
    post_drifted = sorted({str(h) for h in (post_heal_receipt.get("drifted_hosts") or ())})
    target_version = normalize_version(str(post_heal_receipt.get("target_version") or ""))
    healed_hosts = sorted(set(pre_drifted) - set(post_drifted))
    still_drifted = sorted(set(pre_drifted) & set(post_drifted))
    post_ok = bool(post_heal_receipt.get("ok", False))
    promotion_allowed = bool(
        pre_valid and post_valid and post_ok and not post_drifted and not still_drifted
    )
    healed = bool(promotion_allowed and not post_heal_receipt.get("rollout_halted", True))

    heal_receipt: dict[str, Any] = {
        "schema_version": DRIFT_HEAL_SCHEMA_VERSION,
        "ok": healed,
        "healed": healed,
        "target_version": target_version,
        "pre_heal_sha384": pre_heal_receipt.get("sha384"),
        "post_heal_sha384": post_heal_receipt.get("sha384"),
        "pre_heal_receipt_valid": pre_valid,
        "post_heal_receipt_valid": post_valid,
        "pre_drifted_hosts": pre_drifted,
        "healed_hosts": healed_hosts,
        "still_drifted_hosts": still_drifted,
        "promotion_allowed": promotion_allowed,
        "rollout_halted": not promotion_allowed,
        "checked_at": _utc_now_iso() if checked_at is None else str(checked_at),
    }
    heal_receipt["sha384"] = compute_receipt_sha384(heal_receipt)
    return heal_receipt


__all__ = [
    "CONVERGENCE_SCHEMA_VERSION",
    "DRIFT_HEAL_SCHEMA_VERSION",
    "SUPPORTED_OS_PLATFORMS",
    "HostCanarySpec",
    "compute_receipt_sha384",
    "normalize_os_platform",
    "verify_convergence_receipt",
    "verify_drift_heal_convergence",
    "verify_multi_host_canary_convergence",
]
