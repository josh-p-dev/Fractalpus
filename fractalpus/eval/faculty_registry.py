"""Versioned, hash-chained persistence registry for Autonomous Faculties.

Pure Python 3.10+ standard library only.

Stores active/candidate/quarantined/retired/rolled-back faculties and
``FormationMetaUpgradeReceiptV1`` records in an append-only JSONL ledger
(default ``.ops/eval/faculties.jsonl``) with tamper-evident SHA-256 chaining
and version rollback support.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import threading
from typing import Any

from fractalpus.eval.faculty_swap_survival_harness import (
    SubstrateProfile,
    SwapSurvivalReport,
    run_swap_survival_harness,
)
from fractalpus.eval.legible_faculty_contract import (
    FacultyBundle,
    LegibleFacultyContract,
    validate_bundle,
    validate_contract,
)

DEFAULT_FACULTY_REGISTRY_PATH: Path = Path(".ops") / "eval" / "faculties.jsonl"
GENESIS_DIGEST: str = "0" * 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _normalize_family(family: str) -> str:
    return str(family).strip().lower().replace(" ", "_") or "general_defect"


@dataclass(frozen=True)
class FacultyRegistryEntry:
    """Single immutable, hash-chained entry in the faculty registry ledger."""

    record_id: str
    faculty_id: str
    family: str
    version: int
    event_type: str
    status: str
    faculty: dict[str, Any] | None
    calibration_summary: dict[str, Any] | None
    meta_upgrade_receipt: dict[str, Any] | None
    evidence_digest: str | None
    reason: str
    prev_digest: str
    entry_digest: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "faculty_id": self.faculty_id,
            "family": self.family,
            "version": self.version,
            "event_type": self.event_type,
            "status": self.status,
            "faculty": self.faculty,
            "calibration_summary": self.calibration_summary,
            "meta_upgrade_receipt": self.meta_upgrade_receipt,
            "evidence_digest": self.evidence_digest,
            "reason": self.reason,
            "prev_digest": self.prev_digest,
            "entry_digest": self.entry_digest,
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FacultyRegistryEntry:
        if not isinstance(data, Mapping):
            raise ValueError("faculty_registry_entry_must_be_mapping")
        raw_version = data.get("version")
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 0:
            raise ValueError("invalid_faculty_registry_version")
        required_str_fields = (
            "record_id",
            "faculty_id",
            "family",
            "event_type",
            "status",
            "prev_digest",
            "entry_digest",
            "recorded_at",
        )
        for field in required_str_fields:
            value = data.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"invalid_faculty_registry_field:{field}")
        return cls(
            record_id=data["record_id"],
            faculty_id=data["faculty_id"],
            family=data["family"],
            version=raw_version,
            event_type=data["event_type"],
            status=data["status"],
            faculty=dict(data["faculty"]) if isinstance(data.get("faculty"), Mapping) else None,
            calibration_summary=(
                dict(data["calibration_summary"])
                if isinstance(data.get("calibration_summary"), Mapping)
                else None
            ),
            meta_upgrade_receipt=(
                dict(data["meta_upgrade_receipt"])
                if isinstance(data.get("meta_upgrade_receipt"), Mapping)
                else None
            ),
            evidence_digest=(
                str(data["evidence_digest"])
                if data.get("evidence_digest") is not None
                else None
            ),
            reason=str(data.get("reason") or ""),
            prev_digest=data["prev_digest"],
            entry_digest=data["entry_digest"],
            recorded_at=data["recorded_at"],
        )


def _compute_entry_digest(payload_without_digest: Mapping[str, Any]) -> str:
    return _sha256_canonical(payload_without_digest)


def _coerce_faculty_dict(faculty: Any) -> dict[str, Any]:
    if isinstance(faculty, Mapping):
        return dict(faculty)
    to_dict = getattr(faculty, "to_dict", None)
    if callable(to_dict):
        res = to_dict()
        if isinstance(res, Mapping):
            return dict(res)
    raise TypeError(f"faculty must be a Mapping or expose to_dict(), got {type(faculty).__name__}")


class FacultyRegistry:
    """Append-only, hash-chained JSONL registry for versioned faculties & rollback."""

    def __init__(self, path: str | os.PathLike[str] = DEFAULT_FACULTY_REGISTRY_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read_all_unlocked(self) -> list[FacultyRegistryEntry]:
        if not self.path.is_file():
            return []
        entries: list[FacultyRegistryEntry] = []
        raw_text = self.path.read_text(encoding="utf-8")
        for idx, line in enumerate(raw_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            parsed = json.loads(stripped)
            if not isinstance(parsed, Mapping):
                raise ValueError(f"malformed_registry_entry_not_object:line_{idx}")
            entries.append(FacultyRegistryEntry.from_dict(parsed))
        return entries

    def _append_unlocked(
        self,
        *,
        faculty_id: str,
        family: str,
        version: int,
        event_type: str,
        status: str,
        faculty: dict[str, Any] | None,
        calibration_summary: dict[str, Any] | None,
        meta_upgrade_receipt: dict[str, Any] | None,
        evidence_digest: str | None,
        reason: str,
    ) -> FacultyRegistryEntry:
        existing = self._read_all_unlocked()
        prev_digest = existing[-1].entry_digest if existing else GENESIS_DIGEST
        recorded_at = _utc_now_iso()
        record_id = f"freg_{len(existing) + 1:06d}_{_sha256_canonical({'fid': faculty_id, 'v': version, 't': recorded_at, 'p': prev_digest})[:10]}"

        body: dict[str, Any] = {
            "record_id": record_id,
            "faculty_id": faculty_id,
            "family": family,
            "version": int(version),
            "event_type": event_type,
            "status": status,
            "faculty": faculty,
            "calibration_summary": calibration_summary,
            "meta_upgrade_receipt": meta_upgrade_receipt,
            "evidence_digest": evidence_digest,
            "reason": reason,
            "prev_digest": prev_digest,
            "recorded_at": recorded_at,
        }
        entry_digest = _compute_entry_digest(body)
        entry = FacultyRegistryEntry(**body, entry_digest=entry_digest)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(_canonical_json(entry.to_dict()) + "\n")
            fh.flush()
        return entry

    def _next_version_unlocked(self, family: str) -> int:
        versions = [
            e.version
            for e in self._read_all_unlocked()
            if e.family == family and e.event_type != "meta_upgrade"
        ]
        return (max(versions) + 1) if versions else 1

    def register(
        self,
        faculty: Any,
        *,
        event_type: str = "register",
        status: str | None = None,
        calibration_summary: Mapping[str, Any] | None = None,
        evidence_digest: str | None = None,
        reason: str = "",
    ) -> FacultyRegistryEntry:
        """Persist a new versioned faculty snapshot into the append-only registry."""
        if isinstance(faculty, FacultyBundle):
            bundle_validation = validate_bundle(faculty)
            if not bundle_validation.valid:
                raise ValueError(
                    f"invalid_faculty_bundle:{','.join(bundle_validation.violations)}"
                )
        elif isinstance(faculty, LegibleFacultyContract):
            contract_validation = validate_contract(faculty)
            if not contract_validation.valid:
                raise ValueError(
                    f"invalid_faculty_contract:{','.join(contract_validation.violations)}"
                )

        faculty_dict = _coerce_faculty_dict(faculty)
        family = _normalize_family(str(faculty_dict.get("family") or "general_defect"))
        faculty_id = str(
            faculty_dict.get("faculty_id") or faculty_dict.get("bundle_id") or ""
        ).strip()
        if not faculty_id:
            faculty_id = f"faculty_{family}_{_sha256_canonical(faculty_dict)[:10]}"
            faculty_dict["faculty_id"] = faculty_id

        effective_status = str(status or faculty_dict.get("status") or "candidate").strip().lower()
        if calibration_summary is not None:
            for val in calibration_summary.values():
                if not isinstance(val, bool) and isinstance(val, (int, float)) and not math.isfinite(val):
                    raise ValueError("non_finite_calibration_metric")
            if effective_status == "active" and (
                calibration_summary.get("consequential") is False
                or calibration_summary.get("cosmetic_intelligence_detected") is True
            ):
                raise ValueError("unverified_faculty_promotion_denied")
        faculty_dict["family"] = family
        faculty_dict["status"] = effective_status

        with self._lock:
            version = self._next_version_unlocked(family)
            faculty_dict["version"] = version
            return self._append_unlocked(
                faculty_id=faculty_id,
                family=family,
                version=version,
                event_type=str(event_type).strip().lower() or "register",
                status=effective_status,
                faculty=faculty_dict,
                calibration_summary=dict(calibration_summary) if calibration_summary is not None else None,
                meta_upgrade_receipt=None,
                evidence_digest=evidence_digest or (
                    str(faculty_dict["evidence_digest"])
                    if faculty_dict.get("evidence_digest") is not None
                    else None
                ),
                reason=str(reason),
            )

    def register_bundle(
        self,
        bundle: FacultyBundle,
        *,
        family: str = "general_defect",
        status: str = "candidate",
        calibration_summary: Mapping[str, Any] | None = None,
        reason: str = "",
    ) -> FacultyRegistryEntry:
        """Validate a portable ``FacultyBundle`` and its contracts before persisting."""
        bundle_validation = validate_bundle(bundle)
        if not bundle_validation.valid:
            raise ValueError(
                f"invalid_faculty_bundle:{','.join(bundle_validation.violations)}"
            )
        for contract in bundle.contracts:
            contract_validation = validate_contract(contract)
            if not contract_validation.valid:
                raise ValueError(
                    f"invalid_faculty_contract:{','.join(contract_validation.violations)}"
                )

        sealed = bundle.with_computed_digest()
        payload: dict[str, Any] = {
            "faculty_id": sealed.bundle_id,
            "family": _normalize_family(family),
            "status": status,
            "evidence_digest": sealed.evidence_dag_root,
            "integrity_digest": sealed.integrity_digest,
            "bundle": sealed.to_dict(),
        }
        return self.register(
            payload,
            event_type="register_bundle",
            status=status,
            calibration_summary=calibration_summary,
            evidence_digest=sealed.evidence_dag_root,
            reason=reason or "register_validated_bundle",
        )

    def verify_swap_survival(
        self,
        bundle: FacultyBundle,
        benchmark_episodes: Sequence[Mapping[str, Any]],
        *,
        substrates: Sequence[SubstrateProfile] | None = None,
        invariance_tolerance: float = 1.0,
    ) -> SwapSurvivalReport:
        """Run the #365 swap-out survival harness on a bundle across substrates."""
        if (
            isinstance(invariance_tolerance, bool)
            or not isinstance(invariance_tolerance, (int, float))
            or not math.isfinite(invariance_tolerance)
        ):
            raise ValueError("invalid_invariance_tolerance")
        return run_swap_survival_harness(
            bundle,
            benchmark_episodes,
            substrates=substrates,
            invariance_tolerance=invariance_tolerance,
        )

    def record_meta_upgrade(
        self,
        receipt: Any,
        *,
        reason: str = "recursive_formation_meta_upgrade",
    ) -> FacultyRegistryEntry:
        """Append a tamper-evident ``FormationMetaUpgradeReceiptV1`` record."""
        receipt_dict = _coerce_faculty_dict(receipt)
        family = _normalize_family(str(receipt_dict.get("family") or "general_defect"))
        receipt_id = str(receipt_dict.get("receipt_id") or f"meta_{family}_{_sha256_canonical(receipt_dict)[:10]}")

        with self._lock:
            return self._append_unlocked(
                faculty_id=receipt_id,
                family=family,
                version=int(receipt_dict.get("depth") or 1),
                event_type="meta_upgrade",
                status="recorded",
                faculty=None,
                calibration_summary=None,
                meta_upgrade_receipt=receipt_dict,
                evidence_digest=str(receipt_dict.get("receipt_digest") or "") or None,
                reason=str(reason or receipt_dict.get("failure_reason") or ""),
            )

    def history(
        self,
        family: str | None = None,
        *,
        faculty_id: str | None = None,
    ) -> list[FacultyRegistryEntry]:
        """Return ordered registry entries, optionally filtered by family or faculty_id."""
        norm_family = _normalize_family(family) if family is not None else None
        with self._lock:
            entries = self._read_all_unlocked()
        if norm_family is not None:
            entries = [e for e in entries if e.family == norm_family]
        if faculty_id is not None:
            entries = [e for e in entries if e.faculty_id == faculty_id]
        return entries

    def get_version(self, family: str, version: int) -> FacultyRegistryEntry | None:
        """Return the faculty entry for ``(family, version)``, excluding meta-upgrade events."""
        norm_family = _normalize_family(family)
        with self._lock:
            entries = self._read_all_unlocked()
        for entry in entries:
            if (
                entry.family == norm_family
                and entry.event_type != "meta_upgrade"
                and entry.version == int(version)
            ):
                return entry
        return None

    def get_active(self, family: str) -> dict[str, Any] | None:
        """Return the latest active faculty dict for ``family``, or ``None``."""
        norm_family = _normalize_family(family)
        with self._lock:
            entries = self._read_all_unlocked()
        latest_state: FacultyRegistryEntry | None = None
        for entry in entries:
            if entry.family == norm_family and entry.event_type != "meta_upgrade":
                latest_state = entry
        if latest_state is None or latest_state.status != "active" or latest_state.faculty is None:
            return None
        return dict(latest_state.faculty)

    def list_active(self) -> dict[str, dict[str, Any]]:
        """Return a mapping of ``family -> active faculty dict`` for all active families."""
        with self._lock:
            entries = self._read_all_unlocked()
        latest_by_family: dict[str, FacultyRegistryEntry] = {}
        for entry in entries:
            if entry.event_type != "meta_upgrade":
                latest_by_family[entry.family] = entry
        return {
            family: dict(entry.faculty)
            for family, entry in sorted(latest_by_family.items())
            if entry.status == "active" and entry.faculty is not None
        }

    def rollback(
        self,
        family: str,
        *,
        to_version: int | None = None,
        reason: str = "rollback",
    ) -> FacultyRegistryEntry:
        """Roll back ``family`` to an earlier persisted version as a new active record."""
        norm_family = _normalize_family(family)
        with self._lock:
            family_entries = [
                e
                for e in self._read_all_unlocked()
                if e.family == norm_family and e.event_type != "meta_upgrade" and e.faculty is not None
            ]
            if not family_entries:
                raise ValueError(f"no_faculty_history_for_family:{norm_family}")

            target: FacultyRegistryEntry | None = None
            if to_version is not None:
                for entry in family_entries:
                    if entry.version == int(to_version):
                        target = entry
                        break
                if target is None:
                    raise ValueError(f"faculty_version_not_found:{norm_family}:v{to_version}")
            else:
                current = family_entries[-1]
                for entry in reversed(family_entries[:-1]):
                    if entry.faculty_id != current.faculty_id or entry.version != current.version:
                        target = entry
                        break
                if target is None:
                    raise ValueError(f"no_prior_faculty_version_for_rollback:{norm_family}")

            restored = dict(target.faculty or {})
            next_version = max(e.version for e in family_entries) + 1
            restored["version"] = next_version
            restored["status"] = "active"
            restored["rolled_back_from_version"] = family_entries[-1].version
            restored["restored_from_version"] = target.version

            return self._append_unlocked(
                faculty_id=target.faculty_id,
                family=norm_family,
                version=next_version,
                event_type="rollback",
                status="active",
                faculty=restored,
                calibration_summary=target.calibration_summary,
                meta_upgrade_receipt=None,
                evidence_digest=target.evidence_digest,
                reason=str(reason),
            )

    def meta_upgrade_receipts(self, family: str | None = None) -> list[dict[str, Any]]:
        """Return recorded ``FormationMetaUpgradeReceiptV1`` dicts."""
        norm_family = _normalize_family(family) if family is not None else None
        with self._lock:
            entries = self._read_all_unlocked()
        out: list[dict[str, Any]] = []
        for entry in entries:
            if entry.event_type != "meta_upgrade" or entry.meta_upgrade_receipt is None:
                continue
            if norm_family is not None and entry.family != norm_family:
                continue
            out.append(dict(entry.meta_upgrade_receipt))
        return out

    def verify_chain(self) -> dict[str, Any]:
        """Verify tamper-evident SHA-256 chain integrity across all ledger entries."""
        with self._lock:
            if not self.path.is_file():
                return {"ok": True, "entries": 0, "broken_at": None, "reason": "empty_ledger"}
            raw_text = self.path.read_text(encoding="utf-8")

        expected_prev = GENESIS_DIGEST
        count = 0
        for idx, line in enumerate(raw_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return {
                    "ok": False,
                    "entries": count,
                    "broken_at": idx,
                    "reason": f"invalid_json:{exc}",
                }
            if not isinstance(parsed, Mapping):
                return {
                    "ok": False,
                    "entries": count,
                    "broken_at": idx,
                    "reason": "entry_not_object",
                }
            actual_prev = str(parsed.get("prev_digest") or "")
            if actual_prev != expected_prev:
                return {
                    "ok": False,
                    "entries": count,
                    "broken_at": idx,
                    "reason": "prev_digest_mismatch",
                }
            actual_digest = str(parsed.get("entry_digest") or "")
            body = {k: v for k, v in parsed.items() if k != "entry_digest"}
            recomputed = _compute_entry_digest(body)
            if actual_digest != recomputed:
                return {
                    "ok": False,
                    "entries": count,
                    "broken_at": idx,
                    "reason": "entry_digest_mismatch",
                }
            expected_prev = actual_digest
            count += 1

        return {"ok": True, "entries": count, "broken_at": None, "reason": "verified"}


__all__ = [
    "DEFAULT_FACULTY_REGISTRY_PATH",
    "GENESIS_DIGEST",
    "FacultyRegistry",
    "FacultyRegistryEntry",
]
