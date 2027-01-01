# cli-only-intentional: reason=ops smartscripts fleet healing verifier invoked via ops_pack and CLI expiry=2027-06-30
"""Fail-closed verifier for fleet/ops SmartScript self-healing readiness.

Validates that registered fleet/ops SmartScript packs satisfy:
1. Valid deterministic SHA-256 seals (excluding seal fields).
2. Non-empty canonical ``skill_id`` attribution (reusing
   ``fractalpus.smartscripts.receipt_attribution_gate``).
3. Zero degraded, disabled, malformed, duplicate, or dangling step definitions.
4. Passing dry-run parity with matching ``skill_id``.
5. Atomic JSON verification receipts via ``fractalpus.fs_atomic.atomic_write_text``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text
from fractalpus.smartscripts.receipt_attribution_gate import (
    UNKNOWN_SKILL_ID_MARKERS,
    resolve_canonical_skill_id,
)

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "FleetHealingReport",
    "PackHealingVerdict",
    "compute_pack_seal_sha256",
    "verify_fleet_smartscripts_healing",
    "verify_pack_healing",
    "write_fleet_healing_receipt",
]

RECEIPT_SCHEMA_VERSION = "1.0"

_SEAL_FIELDS: frozenset[str] = frozenset({"seal_sha256", "sha256"})
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DEGRADED_STATUSES: frozenset[str] = frozenset(
    {"degraded", "broken", "disabled", "error", "fail", "failed", "unhealthy"}
)
_ACTION_FIELDS: tuple[str, ...] = ("action", "command", "handler", "tool", "run")
_STEP_ID_FIELDS: tuple[str, ...] = ("id", "step_id", "name")

DryRunFn = Callable[[Mapping[str, Any]], Any]


@dataclass(frozen=True)
class PackHealingVerdict:
    """Per-pack verification verdict produced by ``verify_pack_healing``."""

    skill_id: str | None
    pack_id: str
    passed: bool
    seal_ok: bool
    attribution_ok: bool
    steps_ok: bool
    dry_run_ok: bool
    expected_seal_sha256: str
    declared_seal_sha256: str | None
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        return data


@dataclass(frozen=True)
class FleetHealingReport:
    """Aggregate fleet SmartScript self-healing verification report."""

    schema_version: str
    timestamp_utc: str
    passed: bool
    pack_count: int
    passed_count: int
    failed_count: int
    tampered_seals: int
    missing_skill_id: int
    degraded_steps: int
    dry_run_failures: int
    verdicts: tuple[PackHealingVerdict, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "passed": self.passed,
            "pack_count": self.pack_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "failure_counts": {
                "tampered_seals": self.tampered_seals,
                "missing_skill_id": self.missing_skill_id,
                "degraded_steps": self.degraded_steps,
                "dry_run_failures": self.dry_run_failures,
            },
            "verdicts": [v.to_dict() for v in self.verdicts],
        }


def compute_pack_seal_sha256(pack: Mapping[str, Any]) -> str:
    """Compute the canonical deterministic SHA-256 digest for ``pack`` excluding seal fields."""
    canonical_payload = {
        key: value for key, value in pack.items() if key not in _SEAL_FIELDS
    }
    serialized = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _extract_declared_seal(pack: Mapping[str, Any]) -> str | None:
    raw = pack.get("seal_sha256")
    if raw is None:
        raw = pack.get("sha256")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


def _check_seal(pack: Mapping[str, Any]) -> tuple[bool, str, str | None, str | None]:
    expected = compute_pack_seal_sha256(pack)
    declared = _extract_declared_seal(pack)
    if declared is None:
        return False, expected, None, "missing_seal_sha256"
    if not _HEX64_RE.match(declared):
        return False, expected, declared, "malformed_seal_sha256"
    if declared.lower() != expected.lower():
        return False, expected, declared, "tampered_seal_sha256"
    return True, expected, declared, None


def _check_attribution(pack: Mapping[str, Any]) -> tuple[bool, str | None, str | None]:
    raw_skill_id = pack.get("skill_id")
    if isinstance(raw_skill_id, str) and raw_skill_id.strip().lower() in UNKNOWN_SKILL_ID_MARKERS:
        return False, None, "missing_or_placeholder_skill_id"
    resolved, _source = resolve_canonical_skill_id(
        raw_skill_id,
        receipt=pack,
        context=pack,
    )
    if resolved is None or resolved.strip().lower() in UNKNOWN_SKILL_ID_MARKERS:
        return False, None, "missing_or_placeholder_skill_id"
    return True, resolved, None


def _extract_step_id(step: Mapping[str, Any]) -> str | None:
    for field_name in _STEP_ID_FIELDS:
        val = step.get(field_name)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _has_step_action(step: Mapping[str, Any]) -> bool:
    for field_name in _ACTION_FIELDS:
        val = step.get(field_name)
        if isinstance(val, str) and val.strip():
            return True
        if callable(val):
            return True
        if isinstance(val, (list, tuple)) and len(val) > 0:
            return True
        if isinstance(val, Mapping) and len(val) > 0:
            return True
    return False


def _collect_refs(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        refs: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                refs.append(item.strip())
        return refs
    return []


def _check_steps(pack: Mapping[str, Any]) -> tuple[bool, list[str]]:
    steps = pack.get("steps")
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes, bytearray)):
        return False, ["missing_or_invalid_steps"]
    if len(steps) == 0:
        return False, ["empty_steps"]

    reasons: list[str] = []
    seen_ids: set[str] = set()
    ref_pairs: list[tuple[str, str, str]] = []

    for idx, raw_step in enumerate(steps):
        if not isinstance(raw_step, Mapping):
            reasons.append(f"step[{idx}]:not_a_mapping")
            continue

        step_id = _extract_step_id(raw_step)
        if step_id is None:
            reasons.append(f"step[{idx}]:missing_step_id")
            label = f"step[{idx}]"
        else:
            label = step_id
            if step_id in seen_ids:
                reasons.append(f"duplicate_step_id:{step_id}")
            else:
                seen_ids.add(step_id)

        status = str(raw_step.get("status") or "").strip().lower()
        if status in _DEGRADED_STATUSES:
            reasons.append(f"degraded_step_status:{label}:{status}")
        if raw_step.get("degraded") is True:
            reasons.append(f"degraded_step_flag:{label}")
        if raw_step.get("disabled") is True:
            reasons.append(f"disabled_step_flag:{label}")
        if raw_step.get("healthy") is False:
            reasons.append(f"unhealthy_step_flag:{label}")
        if raw_step.get("enabled") is False:
            reasons.append(f"step_not_enabled:{label}")

        if not _has_step_action(raw_step):
            reasons.append(f"missing_step_action:{label}")

        for ref_key in ("depends_on", "next"):
            for target in _collect_refs(raw_step.get(ref_key)):
                ref_pairs.append((label, ref_key, target))

    for label, ref_key, target in ref_pairs:
        if target not in seen_ids:
            reasons.append(f"broken_step_ref:{label}:{ref_key}->{target}")

    return len(reasons) == 0, reasons


def _default_dry_run_fn(pack: Mapping[str, Any]) -> dict[str, Any]:
    skill_id, _source = resolve_canonical_skill_id(
        pack.get("skill_id"),
        receipt=pack,
        context=pack,
    )
    return {
        "ok": skill_id is not None,
        "healthy": skill_id is not None,
        "exit_code": 0 if skill_id is not None else 1,
        "skill_id": skill_id,
    }


def _check_dry_run_parity(
    pack: Mapping[str, Any],
    *,
    expected_skill_id: str | None,
    dry_run_fn: DryRunFn | None,
) -> tuple[bool, str | None]:
    fn = dry_run_fn if dry_run_fn is not None else _default_dry_run_fn
    try:
        result = fn(pack)
    except Exception as exc:  # noqa: BLE001 - fail closed on arbitrary dry-run callback errors
        return False, f"dry_run_exception:{type(exc).__name__}:{exc}"

    if not isinstance(result, Mapping):
        return False, "dry_run_invalid_result"

    if result.get("ok") is False:
        return False, "dry_run_ok_false"
    if result.get("healthy") is False:
        return False, "dry_run_healthy_false"
    exit_code = result.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or exit_code != 0):
        return False, f"dry_run_nonzero_exit_code:{exit_code}"

    returned_skill_id = result.get("skill_id")
    if (
        expected_skill_id is not None
        and returned_skill_id is not None
        and str(returned_skill_id).strip() != expected_skill_id
    ):
        return (
            False,
            f"dry_run_skill_id_mismatch:{returned_skill_id!r}!={expected_skill_id!r}",
        )

    return True, None


def verify_pack_healing(
    pack: Mapping[str, Any],
    *,
    dry_run_fn: DryRunFn | None = None,
) -> PackHealingVerdict:
    """Verify a single SmartScript pack for seal, attribution, step, and dry-run health."""
    reasons: list[str] = []

    seal_ok, expected_seal, declared_seal, seal_reason = _check_seal(pack)
    if seal_reason is not None:
        reasons.append(seal_reason)

    attribution_ok, resolved_skill_id, attr_reason = _check_attribution(pack)
    if attr_reason is not None:
        reasons.append(attr_reason)

    steps_ok, step_reasons = _check_steps(pack)
    reasons.extend(step_reasons)

    dry_run_ok, dry_run_reason = _check_dry_run_parity(
        pack,
        expected_skill_id=resolved_skill_id,
        dry_run_fn=dry_run_fn,
    )
    if dry_run_reason is not None:
        reasons.append(dry_run_reason)

    pack_id = str(pack.get("id") or resolved_skill_id or "unknown-pack")
    passed = seal_ok and attribution_ok and steps_ok and dry_run_ok
    return PackHealingVerdict(
        skill_id=resolved_skill_id,
        pack_id=pack_id,
        passed=passed,
        seal_ok=seal_ok,
        attribution_ok=attribution_ok,
        steps_ok=steps_ok,
        dry_run_ok=dry_run_ok,
        expected_seal_sha256=expected_seal,
        declared_seal_sha256=declared_seal,
        reasons=tuple(reasons),
    )


def write_fleet_healing_receipt(
    report: FleetHealingReport,
    receipt_path: Path | str,
) -> Path:
    """Atomically write a ``FleetHealingReport`` JSON receipt to disk."""
    target = Path(receipt_path)
    payload = json.dumps(report.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(target, payload, encoding="utf-8")
    return target


def verify_fleet_smartscripts_healing(
    packs: Sequence[Mapping[str, Any]],
    *,
    dry_run_fn: DryRunFn | None = None,
    receipt_path: Path | str | None = None,
) -> FleetHealingReport:
    """Verify a sequence of fleet/ops SmartScript packs and optionally emit a receipt."""
    verdicts = tuple(verify_pack_healing(pack, dry_run_fn=dry_run_fn) for pack in packs)
    passed_count = sum(1 for v in verdicts if v.passed)
    failed_count = len(verdicts) - passed_count
    tampered_seals = sum(1 for v in verdicts if not v.seal_ok)
    missing_skill_id = sum(1 for v in verdicts if not v.attribution_ok)
    degraded_steps = sum(1 for v in verdicts if not v.steps_ok)
    dry_run_failures = sum(1 for v in verdicts if not v.dry_run_ok)
    timestamp_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    report = FleetHealingReport(
        schema_version=RECEIPT_SCHEMA_VERSION,
        timestamp_utc=timestamp_utc,
        passed=(failed_count == 0),
        pack_count=len(verdicts),
        passed_count=passed_count,
        failed_count=failed_count,
        tampered_seals=tampered_seals,
        missing_skill_id=missing_skill_id,
        degraded_steps=degraded_steps,
        dry_run_failures=dry_run_failures,
        verdicts=verdicts,
    )
    if receipt_path is not None:
        write_fleet_healing_receipt(report, receipt_path)
    return report
