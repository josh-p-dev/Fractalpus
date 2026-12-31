"""Fail-Closed Defective-Grader Quarantine & Signed Receipt Ledger (#3111).

Pure Python 3.10+ standard library only.

When the Blind-Witness Grader confirms a ``defective_grader`` fault on a
contested CI or PR failure, this module:
1. Emits a tamper-evident, SHA-256 hash-chained ``GraderQuarantineReceiptV1``
   into ``.ops/eval/grader_quarantine.jsonl``.
2. Blocks the failing builder CID from editing its own quarantined test
   assertions (fail-closed on corrupted/unreadable ledgers).
3. Opens a clean, prose-stripped repair spec for an independent verifier.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Literal

SCHEMA_VERSION_V1 = "GraderQuarantineReceiptV1"
DEFAULT_QUARANTINE_LEDGER_RELPATH = Path(".ops") / "eval" / "grader_quarantine.jsonl"
GENESIS_PREV_SHA256 = "0" * 64

FAULT_TAXONOMY: tuple[str, ...] = (
    "bad_implementation",
    "defective_grader",
    "misunderstood_spec",
    "invented_constraint",
)

_LEDGER_LOCK = threading.Lock()
_HEX_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{8,128}$")
_SELF_GRADE_KEYWORDS = frozenset({"self", "self_graded", "builder", "failing_builder"})
_FORBIDDEN_ASSIGNED_ROLES = frozenset({"builder", "failing_builder", "self", "self_repair"})
_REQUIRED_RECEIPT_FIELDS: tuple[str, ...] = (
    "schema_version",
    "receipt_id",
    "timestamp_utc",
    "spec_id",
    "fault_classification",
    "failing_builder_cid",
    "quarantined_test_targets",
    "blocked_builder_edit_targets",
    "expectation_digest",
    "evidence_digest",
    "repair_spec",
    "reason",
    "triage_source",
    "prev_receipt_sha256",
    "receipt_sha256",
)


def _is_valid_digest(val: Any) -> bool:
    """Return True if *val* is a non-empty hex digest string of length 8..128."""
    return isinstance(val, str) and bool(_HEX_DIGEST_RE.fullmatch(val))


def _validate_independence(
    *,
    failing_builder_cid: str,
    triage_source: str,
    repair_spec: Mapping[str, Any],
) -> list[str]:
    """Validate that quarantine triage and repair assignment are independent of the failing builder."""
    errors: list[str] = []
    cid = str(failing_builder_cid).strip()
    cid_lower = cid.lower()
    source = str(triage_source).strip() if isinstance(triage_source, str) else ""
    source_lower = source.lower()

    if not source:
        errors.append("missing_triage_source")
    else:
        if source_lower in _SELF_GRADE_KEYWORDS:
            errors.append(f"self_graded_triage_source:{source}")
        if cid_lower and (source_lower == cid_lower or cid_lower in source_lower):
            errors.append("triage_source_matches_failing_builder")
        if "tainted" in source_lower:
            errors.append("tainted_triage_source")

    if not isinstance(repair_spec, Mapping):
        errors.append("repair_spec_not_a_mapping")
        return errors

    excluded = repair_spec.get("excluded_builder_cid")
    if excluded is not None and str(excluded).strip() and str(excluded).strip() != cid:
        errors.append("excluded_builder_cid_mismatch")

    assigned_role = repair_spec.get("assigned_role")
    if assigned_role is not None:
        role_str = str(assigned_role).strip()
        role_lower = role_str.lower()
        if role_lower in _FORBIDDEN_ASSIGNED_ROLES or (cid_lower and role_lower == cid_lower):
            errors.append(f"non_independent_assigned_role:{role_str}")

    if repair_spec.get("tainted") is True:
        errors.append("repair_spec_tainted")

    return errors


def _validate_receipt_record(rec: Mapping[str, Any]) -> list[str]:
    """Validate schema, required fields, digests, taint status, and independence of a receipt."""
    errors: list[str] = []
    for field in _REQUIRED_RECEIPT_FIELDS:
        if field not in rec:
            errors.append(f"missing_field:{field}")
            continue
        val = rec[field]
        if val is None or (isinstance(val, str) and not val.strip()) or (
            isinstance(val, (list, tuple, dict)) and len(val) == 0
        ):
            errors.append(f"empty_field:{field}")

    if rec.get("schema_version") != SCHEMA_VERSION_V1:
        errors.append(f"unexpected_schema_version:{rec.get('schema_version')!r}")

    if rec.get("fault_classification") != "defective_grader":
        errors.append(f"unexpected_fault_classification:{rec.get('fault_classification')!r}")

    if rec.get("tainted"):
        errors.append("receipt_tainted")

    if str(rec.get("status") or "").strip().lower() == "tainted":
        errors.append("receipt_status_tainted")

    if not _is_valid_digest(rec.get("expectation_digest")):
        errors.append("invalid_expectation_digest")
    if not _is_valid_digest(rec.get("evidence_digest")):
        errors.append("invalid_evidence_digest")

    errors.extend(
        _validate_independence(
            failing_builder_cid=str(rec.get("failing_builder_cid") or ""),
            triage_source=str(rec.get("triage_source") or ""),
            repair_spec=rec.get("repair_spec"),  # type: ignore[arg-type]
        )
    )

    builder_family = str(rec.get("builder_model_family") or "").strip().lower()
    grader_family = str(rec.get("grader_model_family") or "").strip().lower()
    if builder_family and grader_family and builder_family == grader_family:
        errors.append("same_family_non_independent")

    return errors


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_target_path(raw: str) -> str:
    """Normalize a file path to clean POSIX relative form for deterministic matching."""
    cleaned = str(raw).strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _coerce_target_tuple(targets: Sequence[str] | None) -> tuple[str, ...]:
    if not targets:
        return ()
    seen: dict[str, None] = {}
    for item in targets:
        norm = _normalize_target_path(str(item))
        if norm:
            seen[norm] = None
    return tuple(sorted(seen))


def resolve_quarantine_ledger_path(
    *,
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve the active quarantine JSONL ledger path."""
    if ledger_path is not None:
        return Path(ledger_path)
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    return root / DEFAULT_QUARANTINE_LEDGER_RELPATH


@dataclass(frozen=True)
class GraderQuarantineReceiptV1:
    """Signed, hash-chained receipt quarantining a confirmed defective grader."""

    schema_version: str
    receipt_id: str
    timestamp_utc: str
    spec_id: str
    fault_classification: Literal["defective_grader"]
    failing_builder_cid: str
    quarantined_test_targets: tuple[str, ...]
    blocked_builder_edit_targets: tuple[str, ...]
    expectation_digest: str
    evidence_digest: str
    repair_spec: dict[str, Any]
    reason: str
    triage_source: str
    prev_receipt_sha256: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "spec_id": self.spec_id,
            "fault_classification": self.fault_classification,
            "failing_builder_cid": self.failing_builder_cid,
            "quarantined_test_targets": list(self.quarantined_test_targets),
            "blocked_builder_edit_targets": list(self.blocked_builder_edit_targets),
            "expectation_digest": self.expectation_digest,
            "evidence_digest": self.evidence_digest,
            "repair_spec": self.repair_spec,
            "reason": self.reason,
            "triage_source": self.triage_source,
            "prev_receipt_sha256": self.prev_receipt_sha256,
            "receipt_sha256": self.receipt_sha256,
        }


def _compute_receipt_signature(payload_without_sig: Mapping[str, Any]) -> str:
    return _sha256_hex(_canonical_json(payload_without_sig))


def build_independent_repair_spec(
    *,
    spec_id: str,
    requirements: Sequence[str],
    acceptance_criteria: Sequence[str],
    test_targets: Sequence[str],
    observed_failure_outputs: Sequence[str],
    reason: str,
    failing_builder_cid: str,
    expectation_digest: str,
    evidence_digest: str,
) -> dict[str, Any]:
    """Build a clean, prose-stripped repair spec for an independent verifier."""
    return {
        "schema": "IndependentGraderRepairSpecV1",
        "spec_id": str(spec_id),
        "assigned_role": "independent_verifier",
        "excluded_builder_cid": str(failing_builder_cid),
        "fault_classification": "defective_grader",
        "reason": str(reason),
        "requirements": [str(x) for x in requirements],
        "acceptance_criteria": [str(x) for x in acceptance_criteria],
        "quarantined_test_targets": list(_coerce_target_tuple(test_targets)),
        "observed_failure_outputs": [str(x) for x in observed_failure_outputs],
        "expectation_digest": str(expectation_digest),
        "evidence_digest": str(evidence_digest),
        "instructions": (
            "Independently inspect and repair the quarantined grader/test assertions "
            "using only the original specification and raw observed failure outputs. "
            "The failing builder CID is blocked from editing these test assertions."
        ),
    }


def _read_last_chain_hash(path: Path) -> str:
    if not path.exists():
        return GENESIS_PREV_SHA256
    last_hash = GENESIS_PREV_SHA256
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if not isinstance(rec, Mapping):
            raise ValueError("Quarantine ledger contains non-object JSON line")
        sig = str(rec.get("receipt_sha256") or "").strip()
        if not sig:
            raise ValueError("Quarantine ledger entry missing receipt_sha256")
        last_hash = sig
    return last_hash


def emit_quarantine_receipt(
    *,
    spec_id: str,
    failing_builder_cid: str,
    test_targets: Sequence[str],
    expectation_digest: str,
    evidence_digest: str,
    repair_spec: Mapping[str, Any],
    reason: str,
    triage_source: str = "blind_witness",
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
) -> GraderQuarantineReceiptV1:
    """Append a signed, hash-chained ``GraderQuarantineReceiptV1`` record."""
    builder_cid = str(failing_builder_cid).strip()
    if not builder_cid:
        raise ValueError("failing_builder_cid must be a non-empty string")
    if not _is_valid_digest(expectation_digest):
        raise ValueError("expectation_digest must be a valid hex digest string (length 8..128)")
    if not _is_valid_digest(evidence_digest):
        raise ValueError("evidence_digest must be a valid hex digest string (length 8..128)")
    indep_errors = _validate_independence(
        failing_builder_cid=builder_cid,
        triage_source=triage_source,
        repair_spec=repair_spec,
    )
    if indep_errors:
        raise ValueError(f"Independence validation failed: {', '.join(indep_errors)}")

    norm_targets = _coerce_target_tuple(test_targets)
    resolved = resolve_quarantine_ledger_path(repo_root=repo_root, ledger_path=ledger_path)
    ts_utc = datetime.now(timezone.utc).isoformat()

    with _LEDGER_LOCK:
        prev_hash = _read_last_chain_hash(resolved)
        receipt_id_seed = _canonical_json(
            {
                "spec_id": spec_id,
                "failing_builder_cid": builder_cid,
                "targets": list(norm_targets),
                "evidence_digest": evidence_digest,
                "prev_hash": prev_hash,
                "timestamp_utc": ts_utc,
            }
        )
        receipt_id = f"gq-{_sha256_hex(receipt_id_seed)[:16]}"

        unsigned_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION_V1,
            "receipt_id": receipt_id,
            "timestamp_utc": ts_utc,
            "spec_id": str(spec_id),
            "fault_classification": "defective_grader",
            "failing_builder_cid": builder_cid,
            "quarantined_test_targets": list(norm_targets),
            "blocked_builder_edit_targets": list(norm_targets),
            "expectation_digest": str(expectation_digest),
            "evidence_digest": str(evidence_digest),
            "repair_spec": dict(repair_spec),
            "reason": str(reason),
            "triage_source": str(triage_source),
            "prev_receipt_sha256": prev_hash,
        }
        receipt_sha256 = _compute_receipt_signature(unsigned_payload)
        receipt = GraderQuarantineReceiptV1(
            schema_version=SCHEMA_VERSION_V1,
            receipt_id=receipt_id,
            timestamp_utc=ts_utc,
            spec_id=str(spec_id),
            fault_classification="defective_grader",
            failing_builder_cid=builder_cid,
            quarantined_test_targets=norm_targets,
            blocked_builder_edit_targets=norm_targets,
            expectation_digest=str(expectation_digest),
            evidence_digest=str(evidence_digest),
            repair_spec=dict(repair_spec),
            reason=str(reason),
            triage_source=str(triage_source),
            prev_receipt_sha256=prev_hash,
            receipt_sha256=receipt_sha256,
        )

        resolved.parent.mkdir(parents=True, exist_ok=True)
        with resolved.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(_canonical_json(receipt.to_dict()) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    return receipt


def load_quarantine_receipts(
    *,
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Read all receipts from the quarantine JSONL ledger."""
    resolved = resolve_quarantine_ledger_path(repo_root=repo_root, ledger_path=ledger_path)
    if not resolved.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(resolved.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise ValueError(f"Invalid quarantine receipt on line {line_no}: expected JSON object")
        entries.append(parsed)
    return entries


def verify_quarantine_ledger(
    *,
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Verify hash-chain and per-receipt SHA-256 signature integrity."""
    resolved = resolve_quarantine_ledger_path(repo_root=repo_root, ledger_path=ledger_path)
    if not resolved.exists():
        return {
            "ok": True,
            "ledger_path": str(resolved),
            "count": 0,
            "head_sha256": GENESIS_PREV_SHA256,
            "errors": [],
        }

    errors: list[str] = []
    expected_prev = GENESIS_PREV_SHA256
    count = 0

    try:
        lines = resolved.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {
            "ok": False,
            "ledger_path": str(resolved),
            "count": 0,
            "head_sha256": None,
            "errors": [f"read_error:{type(exc).__name__}:{exc}"],
        }

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        count += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"line_{line_no}:json_decode_error:{exc}")
            continue
        if not isinstance(rec, dict):
            errors.append(f"line_{line_no}:not_an_object")
            continue

        for rec_err in _validate_receipt_record(rec):
            errors.append(f"line_{line_no}:{rec_err}")

        recorded_prev = str(rec.get("prev_receipt_sha256") or "")
        if recorded_prev != expected_prev:
            errors.append(
                f"line_{line_no}:prev_hash_mismatch:expected={expected_prev[:12]}:got={recorded_prev[:12]}"
            )

        recorded_sig = str(rec.get("receipt_sha256") or "")
        unsigned = {k: v for k, v in rec.items() if k != "receipt_sha256"}
        computed_sig = _compute_receipt_signature(unsigned)
        if not recorded_sig or recorded_sig != computed_sig:
            errors.append(
                f"line_{line_no}:signature_mismatch:expected={computed_sig[:12]}:got={recorded_sig[:12]}"
            )
            expected_prev = recorded_sig or expected_prev
        else:
            expected_prev = computed_sig

    return {
        "ok": len(errors) == 0,
        "ledger_path": str(resolved),
        "count": count,
        "head_sha256": expected_prev,
        "errors": errors,
    }


def _target_matches(candidate_path: str, quarantined_targets: Sequence[str]) -> bool:
    norm_candidate = _normalize_target_path(candidate_path)
    if not norm_candidate:
        return False
    for raw_q in quarantined_targets:
        norm_q = _normalize_target_path(raw_q)
        if not norm_q:
            continue
        if norm_candidate == norm_q:
            return True
        if norm_candidate.endswith("/" + norm_q) or norm_q.endswith("/" + norm_candidate):
            return True
    return False


def is_builder_edit_blocked(
    builder_cid: str,
    target_path: str,
    *,
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Fail-closed check: is *builder_cid* blocked from editing *target_path*?

    Returns ``(True, receipt_or_error)`` if the builder is quarantined from
    editing the target OR if the quarantine ledger exists and fails integrity
    verification (fail-closed).
    """
    cid = str(builder_cid).strip()
    resolved = resolve_quarantine_ledger_path(repo_root=repo_root, ledger_path=ledger_path)
    if not resolved.exists():
        return False, None

    integrity = verify_quarantine_ledger(ledger_path=resolved)
    if not integrity["ok"]:
        return True, {
            "reason": "quarantine_ledger_corrupted_fail_closed",
            "errors": integrity["errors"],
            "ledger_path": str(resolved),
        }

    receipts = load_quarantine_receipts(ledger_path=resolved)
    for rec in reversed(receipts):
        if str(rec.get("failing_builder_cid") or "").strip() != cid:
            continue
        blocked_targets = list(rec.get("blocked_builder_edit_targets") or ()) + list(
            rec.get("quarantined_test_targets") or ()
        )
        # If no specific target was listed, fail closed on any test edit by that builder.
        if not blocked_targets:
            return True, rec
        if _target_matches(target_path, blocked_targets):
            return True, rec
    return False, None


def enforce_builder_edit_guard(
    builder_cid: str,
    target_path: str,
    *,
    repo_root: str | os.PathLike[str] | None = None,
    ledger_path: str | os.PathLike[str] | None = None,
) -> None:
    """Raise ``PermissionError`` if *builder_cid* is blocked from editing *target_path*."""
    blocked, receipt = is_builder_edit_blocked(
        builder_cid,
        target_path,
        repo_root=repo_root,
        ledger_path=ledger_path,
    )
    if blocked:
        receipt_id = (receipt or {}).get("receipt_id", "ledger-integrity-failure")
        reason = (receipt or {}).get("reason", "defective_grader_quarantined")
        raise PermissionError(
            f"Builder {builder_cid!r} is BLOCKED from editing quarantined target "
            f"{target_path!r} (receipt={receipt_id}, reason={reason}). "
            "Assign an independent verifier using the repair_spec."
        )


__all__ = [
    "DEFAULT_QUARANTINE_LEDGER_RELPATH",
    "FAULT_TAXONOMY",
    "GENESIS_PREV_SHA256",
    "GraderQuarantineReceiptV1",
    "SCHEMA_VERSION_V1",
    "build_independent_repair_spec",
    "emit_quarantine_receipt",
    "enforce_builder_edit_guard",
    "is_builder_edit_blocked",
    "load_quarantine_receipts",
    "resolve_quarantine_ledger_path",
    "verify_quarantine_ledger",
]
