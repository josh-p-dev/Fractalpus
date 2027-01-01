"""Multi-Tenant Tamper-Evident SHA-384 Merkle Audit-Log Streamer & SIEM Exporter.

Maintains isolated, append-only per-tenant NDJSON streams under
``<base_dir>/tenants/<tenant_id>.ndjson``. Each tenant owns an independent
CNSA 2.0 SHA-384 Merkle hash chain starting at ``GENESIS_SHA384`` and ``seq=0``.

All payloads are validated fail-closed against Bucket-A privacy/secret rails
BEFORE opening or appending to any tenant stream file.

Pure Python standard library only.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.ledger import (
    canonical_json_bytes,
    compute_entry_hash,
    compute_merkle_root,
    hash_leaf,
    scan_hard_privacy_rail,
    validate_provenance_payload,
)
from fractalpus.security.cnsa2_digest import genesis_hash_for_alg, is_valid_digest_hex

STREAM_SCHEMA_VERSION: str = "1.0"
SIEM_EVENT_SCHEMA_VERSION: str = "1.0"
DIGEST_ALG_SHA384: str = "sha384"
GENESIS_SHA384: str = genesis_hash_for_alg(DIGEST_ALG_SHA384)
TENANTS_SUBDIR: str = "tenants"

_TENANT_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REQUIRED_RECORD_FIELDS: tuple[str, ...] = (
    "schema_version",
    "tenant_id",
    "seq",
    "timestamp_utc",
    "event_type",
    "payload",
    "digest_alg",
    "prev_sha384",
    "leaf_sha384",
    "entry_sha384",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_tenant_id(tenant_id: Any) -> str:
    """Validate *tenant_id* fail-closed against path traversal and injection."""
    if not isinstance(tenant_id, str):
        raise TypeError(f"tenant_id must be a string, got {type(tenant_id).__name__}")
    if not tenant_id:
        raise ValueError("tenant_id must not be empty")
    if "\x00" in tenant_id:
        raise ValueError("tenant_id must not contain null bytes")
    if ".." in tenant_id or "/" in tenant_id or "\\" in tenant_id:
        raise ValueError(f"tenant_id contains forbidden path characters: {tenant_id!r}")
    if tenant_id.startswith("."):
        raise ValueError(f"tenant_id must not start with '.': {tenant_id!r}")
    if any(ch.isspace() for ch in tenant_id):
        raise ValueError(f"tenant_id must not contain whitespace: {tenant_id!r}")
    if not _TENANT_ID_RE.fullmatch(tenant_id):
        raise ValueError(f"Invalid tenant_id format: {tenant_id!r}")
    return tenant_id


def resolve_tenant_stream_path(base_dir: Path | str, tenant_id: Any) -> Path:
    """Resolve the contained per-tenant NDJSON stream path fail-closed."""
    validated = validate_tenant_id(tenant_id)
    root = Path(base_dir).resolve()
    tenants_dir = (root / TENANTS_SUBDIR).resolve()
    if not tenants_dir.is_relative_to(root):
        raise ValueError("tenants directory escapes base_dir")
    target = (tenants_dir / f"{validated}.ndjson").resolve()
    if not target.is_relative_to(tenants_dir) or not target.is_relative_to(root):
        raise ValueError(f"Resolved path escapes tenant root for {validated!r}")
    return target


@dataclass(frozen=True)
class TenantAuditRecord:
    """A single SHA-384 chained audit record belonging to one tenant."""

    schema_version: str
    tenant_id: str
    seq: int
    timestamp_utc: str
    event_type: str
    payload: dict[str, Any]
    digest_alg: str
    prev_sha384: str
    leaf_sha384: str
    entry_sha384: str

    def core_dict(self) -> dict[str, Any]:
        """Return canonical pre-hash fields committed by ``leaf_sha384``."""
        return {
            "schema_version": self.schema_version,
            "tenant_id": self.tenant_id,
            "seq": self.seq,
            "timestamp_utc": self.timestamp_utc,
            "event_type": self.event_type,
            "payload": self.payload,
            "digest_alg": self.digest_alg,
            "prev_sha384": self.prev_sha384,
        }

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable representation of this record."""
        return asdict(self)


@dataclass(frozen=True)
class TenantStreamVerificationResult:
    """Verification verdict for a single tenant's SHA-384 audit stream."""

    valid: bool
    tenant_id: str
    record_count: int
    merkle_root: str
    chain_tip_sha384: str
    reason: str
    failed_seq: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable verification result."""
        return asdict(self)


def _record_core_from_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": data["schema_version"],
        "tenant_id": data["tenant_id"],
        "seq": data["seq"],
        "timestamp_utc": data["timestamp_utc"],
        "event_type": data["event_type"],
        "payload": data["payload"],
        "digest_alg": data["digest_alg"],
        "prev_sha384": data["prev_sha384"],
    }


def _check_privacy_fail_closed(
    payload: Mapping[str, Any],
    envelope: Mapping[str, Any],
) -> None:
    validate_provenance_payload(payload)
    violations = scan_hard_privacy_rail(envelope)
    if violations:
        raise ReceiptPrivacyError("; ".join(violations))


def format_siem_event(
    record: TenantAuditRecord | Mapping[str, Any],
    *,
    source: str = "fractalpus.multi_tenant_audit_stream",
) -> dict[str, Any]:
    """Format a verified tenant audit record as a SIEM-ready structured event."""
    rec = record.to_dict() if isinstance(record, TenantAuditRecord) else dict(record)
    for key in _REQUIRED_RECORD_FIELDS:
        if key not in rec:
            raise ValueError(f"Record missing required SIEM field: {key}")

    siem_event: dict[str, Any] = {
        "schema_version": SIEM_EVENT_SCHEMA_VERSION,
        "@timestamp": rec["timestamp_utc"],
        "event": {
            "kind": "event",
            "category": ["audit"],
            "action": rec["event_type"],
            "sequence": rec["seq"],
            "provider": source,
        },
        "tenant": {"id": rec["tenant_id"]},
        "hash": {
            "algorithm": DIGEST_ALG_SHA384,
            "prev_sha384": rec["prev_sha384"],
            "leaf_sha384": rec["leaf_sha384"],
            "entry_sha384": rec["entry_sha384"],
        },
        "payload": rec["payload"],
    }
    violations = scan_hard_privacy_rail(siem_event)
    if violations:
        raise ReceiptPrivacyError("; ".join(violations))
    return siem_event


def _verify_record_mapping(
    raw_obj: Any,
    *,
    expected_tenant_id: str,
    expected_seq: int,
    expected_prev: str,
) -> tuple[TenantAuditRecord | None, str | None]:
    if not isinstance(raw_obj, Mapping):
        return None, "record_not_json_object"

    missing = [key for key in _REQUIRED_RECORD_FIELDS if key not in raw_obj]
    if missing:
        return None, f"missing_required_fields:{','.join(missing)}"

    record_tenant = raw_obj["tenant_id"]
    if not isinstance(record_tenant, str) or record_tenant != expected_tenant_id:
        return None, "tenant_id_mismatch"

    seq = raw_obj["seq"]
    if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected_seq:
        return None, "seq_mismatch"

    schema_version = raw_obj["schema_version"]
    if schema_version != STREAM_SCHEMA_VERSION:
        return None, "schema_version_mismatch"

    digest_alg = raw_obj["digest_alg"]
    if digest_alg != DIGEST_ALG_SHA384:
        return None, "digest_alg_mismatch"

    timestamp_utc = raw_obj["timestamp_utc"]
    event_type = raw_obj["event_type"]
    payload = raw_obj["payload"]
    if not isinstance(timestamp_utc, str) or not timestamp_utc:
        return None, "invalid_timestamp_utc"
    if not isinstance(event_type, str) or not event_type:
        return None, "invalid_event_type"
    if not isinstance(payload, Mapping):
        return None, "payload_not_mapping"

    prev_sha384 = raw_obj["prev_sha384"]
    leaf_sha384 = raw_obj["leaf_sha384"]
    entry_sha384 = raw_obj["entry_sha384"]
    if not (
        is_valid_digest_hex(prev_sha384, DIGEST_ALG_SHA384)
        and is_valid_digest_hex(leaf_sha384, DIGEST_ALG_SHA384)
        and is_valid_digest_hex(entry_sha384, DIGEST_ALG_SHA384)
    ):
        return None, "invalid_sha384_digest"

    if not hmac.compare_digest(prev_sha384.lower(), expected_prev.lower()):
        return None, "prev_sha384_chain_break"

    if scan_hard_privacy_rail(raw_obj):
        return None, "privacy_rail_violation"

    core = _record_core_from_mapping(raw_obj)
    recomputed_leaf = hash_leaf(core, digest_alg=DIGEST_ALG_SHA384)
    if not hmac.compare_digest(recomputed_leaf.lower(), leaf_sha384.lower()):
        return None, "leaf_sha384_mismatch"

    recomputed_entry = compute_entry_hash(
        expected_prev.lower(),
        recomputed_leaf.lower(),
        digest_alg=DIGEST_ALG_SHA384,
    )
    if not hmac.compare_digest(recomputed_entry.lower(), entry_sha384.lower()):
        return None, "entry_sha384_mismatch"

    return (
        TenantAuditRecord(
            schema_version=schema_version,
            tenant_id=record_tenant,
            seq=seq,
            timestamp_utc=timestamp_utc,
            event_type=event_type,
            payload=dict(payload),
            digest_alg=digest_alg,
            prev_sha384=prev_sha384.lower(),
            leaf_sha384=leaf_sha384.lower(),
            entry_sha384=entry_sha384.lower(),
        ),
        None,
    )


class MultiTenantAuditStream:
    """Append-only, strictly isolated per-tenant SHA-384 Merkle audit streamer."""

    def __init__(self, base_dir: Path | str) -> None:
        self._base_dir = Path(base_dir).resolve()
        self._locks_guard = threading.Lock()
        self._tenant_locks: dict[str, threading.RLock] = {}

    @property
    def base_dir(self) -> Path:
        """Resolved root directory containing isolated per-tenant NDJSON files."""
        return self._base_dir

    def _get_tenant_lock(self, tenant_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._tenant_locks.get(tenant_id)
            if lock is None:
                lock = threading.RLock()
                self._tenant_locks[tenant_id] = lock
            return lock

    def _verify_and_load_unlocked(
        self,
        tenant_id: str,
        path: Path,
    ) -> tuple[TenantStreamVerificationResult, list[TenantAuditRecord]]:
        empty_root = compute_merkle_root((), digest_alg=DIGEST_ALG_SHA384)
        if not path.exists():
            return (
                TenantStreamVerificationResult(
                    valid=True,
                    tenant_id=tenant_id,
                    record_count=0,
                    merkle_root=empty_root,
                    chain_tip_sha384=GENESIS_SHA384,
                    reason="empty_stream",
                ),
                [],
            )

        if not path.is_file():
            return (
                TenantStreamVerificationResult(
                    valid=False,
                    tenant_id=tenant_id,
                    record_count=0,
                    merkle_root=empty_root,
                    chain_tip_sha384=GENESIS_SHA384,
                    reason="stream_path_not_regular_file",
                ),
                [],
            )

        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return (
                TenantStreamVerificationResult(
                    valid=False,
                    tenant_id=tenant_id,
                    record_count=0,
                    merkle_root=empty_root,
                    chain_tip_sha384=GENESIS_SHA384,
                    reason=f"stream_read_error:{type(exc).__name__}",
                ),
                [],
            )

        if text == "":
            return (
                TenantStreamVerificationResult(
                    valid=True,
                    tenant_id=tenant_id,
                    record_count=0,
                    merkle_root=empty_root,
                    chain_tip_sha384=GENESIS_SHA384,
                    reason="empty_stream",
                ),
                [],
            )

        expected_prev = GENESIS_SHA384
        records: list[TenantAuditRecord] = []
        leaf_hashes: list[str] = []

        for expected_seq, raw_line in enumerate(text.splitlines()):
            if not raw_line:
                return (
                    TenantStreamVerificationResult(
                        valid=False,
                        tenant_id=tenant_id,
                        record_count=len(records),
                        merkle_root=compute_merkle_root(
                            leaf_hashes, digest_alg=DIGEST_ALG_SHA384
                        ),
                        chain_tip_sha384=expected_prev,
                        reason="blank_line_in_stream",
                        failed_seq=expected_seq,
                    ),
                    [],
                )
            try:
                parsed = json.loads(raw_line)
            except (json.JSONDecodeError, ValueError):
                return (
                    TenantStreamVerificationResult(
                        valid=False,
                        tenant_id=tenant_id,
                        record_count=len(records),
                        merkle_root=compute_merkle_root(
                            leaf_hashes, digest_alg=DIGEST_ALG_SHA384
                        ),
                        chain_tip_sha384=expected_prev,
                        reason="invalid_json_line",
                        failed_seq=expected_seq,
                    ),
                    [],
                )

            verified, error_reason = _verify_record_mapping(
                parsed,
                expected_tenant_id=tenant_id,
                expected_seq=expected_seq,
                expected_prev=expected_prev,
            )
            if error_reason is not None or verified is None:
                return (
                    TenantStreamVerificationResult(
                        valid=False,
                        tenant_id=tenant_id,
                        record_count=len(records),
                        merkle_root=compute_merkle_root(
                            leaf_hashes, digest_alg=DIGEST_ALG_SHA384
                        ),
                        chain_tip_sha384=expected_prev,
                        reason=error_reason or "verification_failed",
                        failed_seq=expected_seq,
                    ),
                    [],
                )

            records.append(verified)
            leaf_hashes.append(verified.leaf_sha384)
            expected_prev = verified.entry_sha384

        return (
            TenantStreamVerificationResult(
                valid=True,
                tenant_id=tenant_id,
                record_count=len(records),
                merkle_root=compute_merkle_root(leaf_hashes, digest_alg=DIGEST_ALG_SHA384),
                chain_tip_sha384=expected_prev,
                reason="ok",
                details={"digest_alg": DIGEST_ALG_SHA384},
            ),
            records,
        )

    def append(
        self,
        tenant_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        timestamp_utc: str | None = None,
    ) -> TenantAuditRecord:
        """Append a validated record to *tenant_id*'s isolated SHA-384 chain.

        Fails closed with ``ReceiptPrivacyError`` before creating or touching
        any tenant stream file if Bucket-A privacy/secret checks fail.
        """
        validated_tenant = validate_tenant_id(tenant_id)
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        if not isinstance(payload, Mapping):
            raise TypeError(f"payload must be a mapping, got {type(payload).__name__}")

        ts = timestamp_utc if timestamp_utc is not None else _utc_now_iso()
        if not isinstance(ts, str) or not ts.strip():
            raise ValueError("timestamp_utc must be a non-empty string")

        payload_copy = dict(payload)
        envelope = {
            "tenant_id": validated_tenant,
            "event_type": event_type,
            "timestamp_utc": ts,
            "payload": payload_copy,
        }
        _check_privacy_fail_closed(payload_copy, envelope)

        target_path = resolve_tenant_stream_path(self._base_dir, validated_tenant)
        lock = self._get_tenant_lock(validated_tenant)
        with lock:
            verdict, _ = self._verify_and_load_unlocked(validated_tenant, target_path)
            if not verdict.valid:
                raise ValueError(
                    f"Refusing to append to invalid tenant stream {validated_tenant!r}: "
                    f"{verdict.reason}"
                )

            core = {
                "schema_version": STREAM_SCHEMA_VERSION,
                "tenant_id": validated_tenant,
                "seq": verdict.record_count,
                "timestamp_utc": ts,
                "event_type": event_type,
                "payload": payload_copy,
                "digest_alg": DIGEST_ALG_SHA384,
                "prev_sha384": verdict.chain_tip_sha384,
            }
            leaf_sha384 = hash_leaf(core, digest_alg=DIGEST_ALG_SHA384)
            entry_sha384 = compute_entry_hash(
                verdict.chain_tip_sha384,
                leaf_sha384,
                digest_alg=DIGEST_ALG_SHA384,
            )
            record = TenantAuditRecord(
                schema_version=STREAM_SCHEMA_VERSION,
                tenant_id=validated_tenant,
                seq=verdict.record_count,
                timestamp_utc=ts,
                event_type=event_type,
                payload=payload_copy,
                digest_alg=DIGEST_ALG_SHA384,
                prev_sha384=verdict.chain_tip_sha384,
                leaf_sha384=leaf_sha384,
                entry_sha384=entry_sha384,
            )

            target_path.parent.mkdir(parents=True, exist_ok=True)
            line_bytes = canonical_json_bytes(record.to_dict()) + b"\n"
            with target_path.open("ab") as fh:
                fh.write(line_bytes)
                fh.flush()
                os.fsync(fh.fileno())

            return record

    def verify_tenant_stream(self, tenant_id: str) -> TenantStreamVerificationResult:
        """Verify integrity, isolation, and privacy cleanliness for *tenant_id*."""
        empty_root = compute_merkle_root((), digest_alg=DIGEST_ALG_SHA384)
        try:
            validated_tenant = validate_tenant_id(tenant_id)
            target_path = resolve_tenant_stream_path(self._base_dir, validated_tenant)
        except (TypeError, ValueError) as exc:
            return TenantStreamVerificationResult(
                valid=False,
                tenant_id=str(tenant_id),
                record_count=0,
                merkle_root=empty_root,
                chain_tip_sha384=GENESIS_SHA384,
                reason=f"invalid_tenant_id:{exc}",
            )

        lock = self._get_tenant_lock(validated_tenant)
        with lock:
            verdict, _ = self._verify_and_load_unlocked(validated_tenant, target_path)
            return verdict

    def read_tenant_records(self, tenant_id: str) -> list[TenantAuditRecord]:
        """Return verified records belonging solely to *tenant_id*."""
        validated_tenant = validate_tenant_id(tenant_id)
        target_path = resolve_tenant_stream_path(self._base_dir, validated_tenant)
        lock = self._get_tenant_lock(validated_tenant)
        with lock:
            verdict, records = self._verify_and_load_unlocked(validated_tenant, target_path)
            if not verdict.valid:
                raise ValueError(
                    f"Tenant stream {validated_tenant!r} failed verification: {verdict.reason}"
                )
            return records

    def export_tenant_siem_ndjson(
        self,
        tenant_id: str,
        output_path: Path | str | None = None,
        *,
        source: str = "fractalpus.multi_tenant_audit_stream",
    ) -> tuple[str, TenantStreamVerificationResult]:
        """Verify *tenant_id*'s stream fail-closed and export SIEM-ready NDJSON."""
        validated_tenant = validate_tenant_id(tenant_id)
        target_path = resolve_tenant_stream_path(self._base_dir, validated_tenant)
        lock = self._get_tenant_lock(validated_tenant)
        with lock:
            verdict, records = self._verify_and_load_unlocked(validated_tenant, target_path)
            if not verdict.valid:
                raise ValueError(
                    f"Tenant stream {validated_tenant!r} failed verification: {verdict.reason}"
                )
            siem_lines = [
                canonical_json_bytes(format_siem_event(rec, source=source)).decode("utf-8")
                for rec in records
            ]
            ndjson_text = ("\n".join(siem_lines) + "\n") if siem_lines else ""

        if output_path is not None:
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(ndjson_text, encoding="utf-8", newline="\n")

        return ndjson_text, verdict
