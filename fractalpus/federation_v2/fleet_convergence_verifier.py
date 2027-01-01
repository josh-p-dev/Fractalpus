"""Fleet-wide Convergence & Tenant Isolation Verifier for Federation v2.

Composes ``evaluate_tenant_isolation`` with ``convergence_receipt_ledger``
health and split-brain checks to emit a single tamper-evident, fail-closed
``FleetConvergenceReceipt``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.federation_v2.tenant_isolation_guard import (
    evaluate_tenant_isolation,
)
from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    check_convergence_receipt_health,
    detect_split_brain,
    load_convergence_ledger,
    normalize_version,
)

SCHEMA_VERSION = "fleet_convergence_verifier.v1"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _compute_receipt_digest(body: Mapping[str, Any]) -> str:
    filtered = {k: v for k, v in body.items() if k != "sha256_digest"}
    return hashlib.sha256(_canonical_json_bytes(filtered)).hexdigest()


@dataclasses.dataclass(frozen=True)
class FleetRepoVerification:
    """Per-repository tenant isolation and upgrade convergence result."""

    repo_id: str
    repo_hash: str
    isolated: bool
    converged: bool
    target_version: str | None
    latest_receipt_id: str | None
    violations: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_id": self.repo_id,
            "repo_hash": self.repo_hash,
            "isolated": self.isolated,
            "converged": self.converged,
            "target_version": self.target_version,
            "latest_receipt_id": self.latest_receipt_id,
            "violations": [dict(v) for v in self.violations],
        }


@dataclasses.dataclass(frozen=True)
class FleetConvergenceReceipt:
    """Tamper-evident receipt summarizing fleet-wide convergence and isolation."""

    schema_version: str
    passed: bool
    isolated: bool
    converged: bool
    expected_version: str | None
    repos: tuple[FleetRepoVerification, ...]
    violations: tuple[dict[str, Any], ...]
    checked_utc: str
    sha256_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "isolated": self.isolated,
            "converged": self.converged,
            "expected_version": self.expected_version,
            "repos": [r.to_dict() for r in self.repos],
            "violations": [dict(v) for v in self.violations],
            "checked_utc": self.checked_utc,
            "sha256_digest": self.sha256_digest,
        }


class FleetConvergenceError(RuntimeError):
    """Raised when fleet convergence verification fails and raise_on_failure=True."""

    def __init__(
        self,
        receipt: FleetConvergenceReceipt,
        *,
        message: str | None = None,
    ) -> None:
        self.receipt = receipt
        codes = sorted({str(v.get("code", "unknown")) for v in receipt.violations})
        super().__init__(
            message
            or f"Fleet convergence verification failed with "
            f"{len(receipt.violations)} violation(s): {', '.join(codes)}."
        )


def _check_inline_receipt(
    repo_id: str,
    raw_receipt: Any,
    *,
    norm_expected: str | None,
    require_native_binary: bool,
) -> tuple[bool, str | None, str | None, list[dict[str, Any]]]:
    violations: list[dict[str, Any]] = []
    if not isinstance(raw_receipt, dict):
        violations.append(
            {
                "repo_id": repo_id,
                "code": "convergence_ledger_invalid",
                "detail": "Inline convergence receipt must be a JSON object.",
            }
        )
        return False, None, None, violations

    sb = detect_split_brain(raw_receipt, require_native_binary=require_native_binary)
    raw_target = raw_receipt.get("target_version")
    target_version = (
        normalize_version(raw_target)
        if isinstance(raw_target, str) and raw_target.strip()
        else None
    )
    latest_receipt_id = (
        str(raw_receipt.get("receipt_id"))
        if raw_receipt.get("receipt_id") is not None
        else None
    )

    if sb["split_brain"]:
        reasons = "; ".join(str(r) for r in sb["reasons"]) or "split-brain detected"
        violations.append(
            {
                "repo_id": repo_id,
                "code": "split_brain_version_skew",
                "detail": reasons,
            }
        )

    if norm_expected is not None and target_version != norm_expected:
        violations.append(
            {
                "repo_id": repo_id,
                "code": "version_mismatch",
                "detail": (
                    f"Receipt target_version {target_version!r} does not match "
                    f"expected {norm_expected!r}."
                ),
            }
        )

    drifted_count = raw_receipt.get("drifted_count", 0)
    has_drift = (
        isinstance(drifted_count, (int, float))
        and not isinstance(drifted_count, bool)
        and drifted_count > 0
    )
    if has_drift:
        violations.append(
            {
                "repo_id": repo_id,
                "code": "convergence_failed",
                "detail": f"Receipt reports drifted_count={drifted_count}.",
            }
        )
    elif not bool(raw_receipt.get("ok", False)) and not violations:
        violations.append(
            {
                "repo_id": repo_id,
                "code": "convergence_failed",
                "detail": "Receipt marked ok=False.",
            }
        )

    return len(violations) == 0, target_version, latest_receipt_id, violations


def _check_ledger_path(
    repo_id: str,
    effective_ledger_path: str | Path,
    *,
    expected_version: str | None,
    require_native_binary: bool,
) -> tuple[bool, str | None, str | None, list[dict[str, Any]]]:
    violations: list[dict[str, Any]] = []
    loaded = load_convergence_ledger(effective_ledger_path)
    if not loaded["ok"]:
        code = (
            "missing_convergence_receipt"
            if not loaded["exists"]
            else "convergence_ledger_invalid"
        )
        violations.append(
            {
                "repo_id": repo_id,
                "code": code,
                "detail": str(loaded.get("error") or "convergence ledger unavailable"),
            }
        )
        return False, None, None, violations

    latest = loaded.get("latest")
    if not isinstance(latest, dict):
        violations.append(
            {
                "repo_id": repo_id,
                "code": "missing_convergence_receipt",
                "detail": "Convergence ledger contains no latest receipt.",
            }
        )
        return False, None, None, violations

    health = check_convergence_receipt_health(
        effective_ledger_path,
        expected_version=expected_version,
        require_native_binary=require_native_binary,
    )
    target_version = health.get("target_version")
    latest_receipt_id = health.get("latest_receipt_id")

    if health.get("split_brain"):
        violations.append(
            {
                "repo_id": repo_id,
                "code": "split_brain_version_skew",
                "detail": "; ".join(str(r) for r in health.get("reasons", ()))
                or "split-brain version skew detected",
            }
        )

    if health.get("stale_or_missing"):
        violations.append(
            {
                "repo_id": repo_id,
                "code": "version_mismatch",
                "detail": "; ".join(str(r) for r in health.get("reasons", ()))
                or "convergence receipt version mismatch",
            }
        )

    drifted_count = latest.get("drifted_count", 0)
    has_drift = (
        isinstance(drifted_count, (int, float))
        and not isinstance(drifted_count, bool)
        and drifted_count > 0
    )
    if has_drift:
        violations.append(
            {
                "repo_id": repo_id,
                "code": "convergence_failed",
                "detail": f"Convergence ledger reports drifted_count={drifted_count}.",
            }
        )
    elif not health.get("ok") and not violations:
        violations.append(
            {
                "repo_id": repo_id,
                "code": "convergence_failed",
                "detail": "; ".join(str(r) for r in health.get("reasons", ()))
                or "convergence health check failed",
            }
        )

    return len(violations) == 0, target_version, latest_receipt_id, violations


def verify_fleet_convergence(
    fleet_repos: Sequence[Mapping[str, Any]],
    *,
    ledger_path: str | Path | None = None,
    expected_version: str | None = None,
    require_native_binary: bool = False,
    allowed_tenant_hashes: Iterable[str] | None = None,
    forbidden_identifiers: Iterable[str] = (),
    stage: str = "fleet_federation",
    raise_on_failure: bool = False,
) -> FleetConvergenceReceipt:
    """Verify tenant isolation and upgrade convergence across a fleet of repos."""
    checked_utc = _utc_now_iso()
    norm_expected = (
        normalize_version(expected_version)
        if expected_version is not None and expected_version.strip()
        else None
    )

    all_violations: list[dict[str, Any]] = []
    repo_results: list[FleetRepoVerification] = []

    if not fleet_repos:
        all_violations.append(
            {
                "repo_id": "*",
                "code": "empty_fleet",
                "detail": "fleet_repos must contain at least one repository entry.",
            }
        )
        body: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "passed": False,
            "isolated": False,
            "converged": False,
            "expected_version": norm_expected,
            "repos": [],
            "violations": all_violations,
            "checked_utc": checked_utc,
        }
        receipt = FleetConvergenceReceipt(
            schema_version=SCHEMA_VERSION,
            passed=False,
            isolated=False,
            converged=False,
            expected_version=norm_expected,
            repos=(),
            violations=tuple(all_violations),
            checked_utc=checked_utc,
            sha256_digest=_compute_receipt_digest(body),
        )
        if raise_on_failure:
            raise FleetConvergenceError(receipt)
        return receipt

    fleet_isolated = True
    fleet_converged = True

    for entry in fleet_repos:
        repo_id = str(entry.get("repo_id", ""))
        repo_hash = str(entry.get("repo_hash", ""))
        repo_violations: list[dict[str, Any]] = []

        # (a) Tenant isolation evaluation
        iso_receipt = evaluate_tenant_isolation(
            entry.get("payload", {}),
            stage=stage,
            source_repo_hash=repo_hash,
            target_repo_hash=entry.get("target_repo_hash"),
            expected_source_repo_hash=entry.get("expected_source_repo_hash", repo_hash),
            forbidden_identifiers=forbidden_identifiers,
            source_repo_path=entry.get("source_repo_path"),
            allowed_tenant_hashes=allowed_tenant_hashes,
        )
        repo_isolated = iso_receipt.passed
        if not repo_isolated:
            fleet_isolated = False
            for v in iso_receipt.violations:
                repo_violations.append(
                    {
                        "repo_id": repo_id,
                        "code": v.code,
                        "field_path": v.field_path,
                        "detail": v.detail,
                    }
                )

        # (b) Upgrade convergence check
        effective_ledger = entry.get("ledger_path", ledger_path)
        if effective_ledger is not None:
            repo_converged, target_version, latest_receipt_id, conv_violations = (
                _check_ledger_path(
                    repo_id,
                    effective_ledger,
                    expected_version=norm_expected,
                    require_native_binary=require_native_binary,
                )
            )
        elif "receipt" in entry and entry["receipt"] is not None:
            repo_converged, target_version, latest_receipt_id, conv_violations = (
                _check_inline_receipt(
                    repo_id,
                    entry["receipt"],
                    norm_expected=norm_expected,
                    require_native_binary=require_native_binary,
                )
            )
        else:
            repo_converged = False
            target_version = None
            latest_receipt_id = None
            conv_violations = [
                {
                    "repo_id": repo_id,
                    "code": "missing_convergence_receipt",
                    "detail": "Neither ledger_path nor inline receipt was provided.",
                }
            ]

        if not repo_converged:
            fleet_converged = False
            repo_violations.extend(conv_violations)

        all_violations.extend(repo_violations)
        repo_results.append(
            FleetRepoVerification(
                repo_id=repo_id,
                repo_hash=repo_hash,
                isolated=repo_isolated,
                converged=repo_converged,
                target_version=target_version,
                latest_receipt_id=latest_receipt_id,
                violations=tuple(repo_violations),
            )
        )

    passed = fleet_isolated and fleet_converged and len(all_violations) == 0
    body = {
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "isolated": fleet_isolated,
        "converged": fleet_converged,
        "expected_version": norm_expected,
        "repos": [r.to_dict() for r in repo_results],
        "violations": all_violations,
        "checked_utc": checked_utc,
    }
    receipt = FleetConvergenceReceipt(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        isolated=fleet_isolated,
        converged=fleet_converged,
        expected_version=norm_expected,
        repos=tuple(repo_results),
        violations=tuple(all_violations),
        checked_utc=checked_utc,
        sha256_digest=_compute_receipt_digest(body),
    )
    if raise_on_failure and not passed:
        raise FleetConvergenceError(receipt)
    return receipt


def verify_fleet_receipt_digest(
    receipt: FleetConvergenceReceipt | Mapping[str, Any],
) -> bool:
    """Recompute the canonical SHA-256 digest and compare in constant time."""
    if isinstance(receipt, FleetConvergenceReceipt):
        data = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = dict(receipt)
    else:
        return False
    claimed = data.get("sha256_digest")
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    expected = _compute_receipt_digest(data)
    return hmac.compare_digest(expected, claimed)


__all__ = [
    "SCHEMA_VERSION",
    "FleetConvergenceError",
    "FleetConvergenceReceipt",
    "FleetRepoVerification",
    "verify_fleet_convergence",
    "verify_fleet_receipt_digest",
]
