"""Deterministic Merkle Chain Integrity Auditor.

Pure Python standard library + existing internal ``fractalpus.merkle_provenance.ledger``
imports. Zero import-time side effects, zero network calls, zero concurrency caps.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.ledger import (
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    LedgerEntry,
    MerkleFrontier,
    canonical_json_bytes,
    compute_entry_hash,
    hash_leaf,
)

_REQUIRED_STR_FIELDS: tuple[str, ...] = ("timestamp_utc", "action_type", "actor")
_REQUIRED_DIGEST_FIELDS: tuple[str, ...] = ("leaf_hash", "entry_hash", "merkle_root")


@dataclass(frozen=True)
class ChainAnomaly:
    """Single fail-closed anomaly detected during chain integrity auditing."""

    kind: str
    seq: int | None
    line_number: int | None
    reason: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "seq": self.seq,
            "line_number": self.line_number,
            "reason": self.reason,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class ChainIntegrityAuditReportV1:
    """Deterministic v1 audit report for a Merkle provenance chain."""

    valid: bool
    entry_count: int
    merkle_root: str
    anomalies: tuple[ChainAnomaly, ...]
    genesis_hash: str
    head_hash: str
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "entry_count": self.entry_count,
            "merkle_root": self.merkle_root,
            "anomalies": [anomaly.to_dict() for anomaly in self.anomalies],
            "genesis_hash": self.genesis_hash,
            "head_hash": self.head_hash,
            "receipt_digest": self.receipt_digest,
        }


def _is_valid_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


def _build_report(
    *,
    entry_count: int,
    merkle_root: str,
    anomalies: Sequence[ChainAnomaly],
    genesis_hash: str,
    head_hash: str,
) -> ChainIntegrityAuditReportV1:
    anomaly_tuple = tuple(anomalies)
    valid = len(anomaly_tuple) == 0
    body: dict[str, Any] = {
        "valid": valid,
        "entry_count": entry_count,
        "merkle_root": merkle_root,
        "anomalies": [anomaly.to_dict() for anomaly in anomaly_tuple],
        "genesis_hash": genesis_hash,
        "head_hash": head_hash,
    }
    receipt_digest = hashlib.sha256(canonical_json_bytes(body)).hexdigest()
    return ChainIntegrityAuditReportV1(
        valid=valid,
        entry_count=entry_count,
        merkle_root=merkle_root,
        anomalies=anomaly_tuple,
        genesis_hash=genesis_hash,
        head_hash=head_hash,
        receipt_digest=receipt_digest,
    )


def _extract_raw_seq(record: Mapping[str, Any]) -> int | None:
    raw = record.get("seq")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def _audit_records(
    records: Sequence[tuple[int | None, Any]],
    *,
    genesis_hash: str,
    initial_anomalies: Sequence[ChainAnomaly] = (),
) -> ChainIntegrityAuditReportV1:
    anomalies: list[ChainAnomaly] = list(initial_anomalies)
    if not _is_valid_sha256_hex(genesis_hash):
        anomalies.append(
            ChainAnomaly(
                kind="invalid_digest",
                seq=None,
                line_number=None,
                reason="genesis_hash must be a valid 64-character hex SHA-256 digest",
                details={"field": "genesis_hash"},
            )
        )

    frontier = MerkleFrontier()
    expected_seq = 0
    expected_prev_hash = genesis_hash
    head_hash = genesis_hash
    seen_seqs: set[int] = set()
    seen_entry_hashes: set[str] = set()
    parent_to_entries: dict[str, set[str]] = {}
    seq_to_entries: dict[int, set[str]] = {}
    entry_count = 0

    for entry_index, (line_number, item) in enumerate(records):
        if isinstance(item, LedgerEntry):
            record: Mapping[str, Any] = item.to_dict()
        elif isinstance(item, Mapping):
            record = item
        else:
            anomalies.append(
                ChainAnomaly(
                    kind="non_object_record",
                    seq=None,
                    line_number=line_number,
                    reason=(
                        f"expected LedgerEntry or mapping, got {type(item).__name__}"
                    ),
                    details={"type": type(item).__name__, "index": entry_index},
                )
            )
            continue

        entry_count += 1
        seq_hint = _extract_raw_seq(record)
        record_ok_for_core = True

        # 1. Validate seq
        seq: int | None = None
        if "seq" not in record:
            anomalies.append(
                ChainAnomaly(
                    kind="missing_field",
                    seq=None,
                    line_number=line_number,
                    reason="missing required field 'seq'",
                    details={"field": "seq"},
                )
            )
            record_ok_for_core = False
        else:
            raw_seq = record["seq"]
            if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 0:
                anomalies.append(
                    ChainAnomaly(
                        kind="invalid_field_type",
                        seq=None,
                        line_number=line_number,
                        reason="field 'seq' must be a non-negative integer",
                        details={"field": "seq", "type": type(raw_seq).__name__},
                    )
                )
                record_ok_for_core = False
            else:
                seq = raw_seq

        # 2. Validate required string fields
        str_values: dict[str, str] = {}
        for field_name in _REQUIRED_STR_FIELDS:
            if field_name not in record:
                anomalies.append(
                    ChainAnomaly(
                        kind="missing_field",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=f"missing required field '{field_name}'",
                        details={"field": field_name},
                    )
                )
                record_ok_for_core = False
            else:
                raw_val = record[field_name]
                if not isinstance(raw_val, str):
                    anomalies.append(
                        ChainAnomaly(
                            kind="invalid_field_type",
                            seq=seq_hint,
                            line_number=line_number,
                            reason=f"field '{field_name}' must be a string",
                            details={
                                "field": field_name,
                                "type": type(raw_val).__name__,
                            },
                        )
                    )
                    record_ok_for_core = False
                else:
                    str_values[field_name] = raw_val

        # 3. Validate payload
        payload: dict[str, Any] | None = None
        if "payload" not in record:
            anomalies.append(
                ChainAnomaly(
                    kind="missing_field",
                    seq=seq_hint,
                    line_number=line_number,
                    reason="missing required field 'payload'",
                    details={"field": "payload"},
                )
            )
            record_ok_for_core = False
        else:
            raw_payload = record["payload"]
            if not isinstance(raw_payload, Mapping):
                anomalies.append(
                    ChainAnomaly(
                        kind="invalid_field_type",
                        seq=seq_hint,
                        line_number=line_number,
                        reason="field 'payload' must be a mapping",
                        details={
                            "field": "payload",
                            "type": type(raw_payload).__name__,
                        },
                    )
                )
                record_ok_for_core = False
            else:
                payload = dict(raw_payload)

        # 4. Validate prev_entry_hash (and alias prev_hash)
        has_prev_entry = "prev_entry_hash" in record
        has_prev_alias = "prev_hash" in record
        prev_entry_hash: str | None = None
        prev_entry_hash_valid = False

        if not has_prev_entry and not has_prev_alias:
            anomalies.append(
                ChainAnomaly(
                    kind="missing_field",
                    seq=seq_hint,
                    line_number=line_number,
                    reason="missing required field 'prev_entry_hash' (or alias 'prev_hash')",
                    details={"field": "prev_entry_hash"},
                )
            )
            record_ok_for_core = False
        elif has_prev_entry and has_prev_alias and record["prev_entry_hash"] != record["prev_hash"]:
            anomalies.append(
                ChainAnomaly(
                    kind="invalid_field_type",
                    seq=seq_hint,
                    line_number=line_number,
                    reason="conflicting values for 'prev_entry_hash' and alias 'prev_hash'",
                    details={
                        "field": "prev_entry_hash",
                        "prev_entry_hash": record["prev_entry_hash"],
                        "prev_hash": record["prev_hash"],
                    },
                )
            )
            record_ok_for_core = False
        else:
            raw_prev = record["prev_entry_hash"] if has_prev_entry else record["prev_hash"]
            prev_field = "prev_entry_hash" if has_prev_entry else "prev_hash"
            if not isinstance(raw_prev, str):
                anomalies.append(
                    ChainAnomaly(
                        kind="invalid_field_type",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=f"field '{prev_field}' must be a string",
                        details={"field": prev_field, "type": type(raw_prev).__name__},
                    )
                )
                record_ok_for_core = False
            elif not _is_valid_sha256_hex(raw_prev):
                anomalies.append(
                    ChainAnomaly(
                        kind="invalid_digest",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=f"field '{prev_field}' must be a valid 64-character hex SHA-256 digest",
                        details={"field": prev_field},
                    )
                )
                record_ok_for_core = False
            else:
                prev_entry_hash = raw_prev
                prev_entry_hash_valid = True

        # 5. Validate required digest fields
        digest_values: dict[str, str] = {}
        for field_name in _REQUIRED_DIGEST_FIELDS:
            if field_name not in record:
                anomalies.append(
                    ChainAnomaly(
                        kind="missing_field",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=f"missing required field '{field_name}'",
                        details={"field": field_name},
                    )
                )
            else:
                raw_digest = record[field_name]
                if not isinstance(raw_digest, str):
                    anomalies.append(
                        ChainAnomaly(
                            kind="invalid_field_type",
                            seq=seq_hint,
                            line_number=line_number,
                            reason=f"field '{field_name}' must be a string",
                            details={
                                "field": field_name,
                                "type": type(raw_digest).__name__,
                            },
                        )
                    )
                elif not _is_valid_sha256_hex(raw_digest):
                    anomalies.append(
                        ChainAnomaly(
                            kind="invalid_digest",
                            seq=seq_hint,
                            line_number=line_number,
                            reason=f"field '{field_name}' must be a valid 64-character hex SHA-256 digest",
                            details={"field": field_name},
                        )
                    )
                else:
                    digest_values[field_name] = raw_digest

        # 6. Sequence ordering & duplicate seq checks
        stored_entry_hash = digest_values.get("entry_hash")
        entry_identity = (
            stored_entry_hash if stored_entry_hash is not None else f"__idx_{entry_index}"
        )
        fork_reported = False

        if seq is not None:
            if seq in seen_seqs:
                anomalies.append(
                    ChainAnomaly(
                        kind="duplicate_seq",
                        seq=seq,
                        line_number=line_number,
                        reason=f"duplicate sequence number {seq}",
                        details={"seq": seq},
                    )
                )
                prior_entries = seq_to_entries.setdefault(seq, set())
                prior_entries.add(entry_identity)
                if len(prior_entries) > 1:
                    anomalies.append(
                        ChainAnomaly(
                            kind="fork_detected",
                            seq=seq,
                            line_number=line_number,
                            reason=f"multiple distinct entries share sequence number {seq}",
                            details={"seq": seq, "distinct_entries": len(prior_entries)},
                        )
                    )
                    fork_reported = True
            else:
                if seq > expected_seq:
                    anomalies.append(
                        ChainAnomaly(
                            kind="seq_gap",
                            seq=seq,
                            line_number=line_number,
                            reason=f"sequence gap: expected {expected_seq}, got {seq}",
                            details={"expected_seq": expected_seq, "actual_seq": seq},
                        )
                    )
                elif seq < expected_seq:
                    anomalies.append(
                        ChainAnomaly(
                            kind="seq_out_of_order",
                            seq=seq,
                            line_number=line_number,
                            reason=f"sequence out of order: expected {expected_seq}, got {seq}",
                            details={"expected_seq": expected_seq, "actual_seq": seq},
                        )
                    )
                seen_seqs.add(seq)
                seq_to_entries.setdefault(seq, set()).add(entry_identity)
                if seq >= expected_seq:
                    expected_seq = seq + 1

        # 7. Fork detection on shared prev_entry_hash parent & linkage checks
        if prev_entry_hash_valid and prev_entry_hash is not None:
            siblings = parent_to_entries.setdefault(prev_entry_hash, set())
            siblings.add(entry_identity)
            if len(siblings) > 1 and not fork_reported:
                anomalies.append(
                    ChainAnomaly(
                        kind="fork_detected",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=(
                            f"multiple distinct entries share parent prev_entry_hash "
                            f"{prev_entry_hash}"
                        ),
                        details={
                            "prev_entry_hash": prev_entry_hash,
                            "distinct_children": len(siblings),
                        },
                    )
                )

            if entry_index == 0 or seq == 0:
                if prev_entry_hash != genesis_hash:
                    anomalies.append(
                        ChainAnomaly(
                            kind="genesis_prev_hash_mismatch",
                            seq=seq_hint,
                            line_number=line_number,
                            reason=(
                                f"genesis prev_entry_hash mismatch: expected {genesis_hash}, "
                                f"got {prev_entry_hash}"
                            ),
                            details={
                                "expected_prev_entry_hash": genesis_hash,
                                "actual_prev_entry_hash": prev_entry_hash,
                            },
                        )
                    )
            elif prev_entry_hash != expected_prev_hash:
                anomalies.append(
                    ChainAnomaly(
                        kind="linkage_break",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=(
                            f"hash-chain linkage break: expected {expected_prev_hash}, "
                            f"got {prev_entry_hash}"
                        ),
                        details={
                            "expected_prev_entry_hash": expected_prev_hash,
                            "actual_prev_entry_hash": prev_entry_hash,
                        },
                    )
                )

        # 8. Replay check on duplicate entry_hash
        if stored_entry_hash is not None:
            if stored_entry_hash in seen_entry_hashes:
                anomalies.append(
                    ChainAnomaly(
                        kind="duplicate_entry_hash",
                        seq=seq_hint,
                        line_number=line_number,
                        reason=f"duplicate entry_hash (replay): {stored_entry_hash}",
                        details={"entry_hash": stored_entry_hash},
                    )
                )
            seen_entry_hashes.add(stored_entry_hash)

        # 9. Recompute leaf_hash, entry_hash, and merkle_root
        recomputed_leaf: str | None = None
        recomputed_entry_hash: str | None = None
        if record_ok_for_core and seq is not None and payload is not None and prev_entry_hash is not None:
            core_dict: dict[str, Any] = {
                "seq": seq,
                "timestamp_utc": str_values["timestamp_utc"],
                "action_type": str_values["action_type"],
                "actor": str_values["actor"],
                "payload": payload,
                "prev_entry_hash": prev_entry_hash,
            }
            recomputed_leaf = hash_leaf(core_dict)
            stored_leaf = digest_values.get("leaf_hash")
            if stored_leaf is not None and stored_leaf != recomputed_leaf:
                anomalies.append(
                    ChainAnomaly(
                        kind="leaf_hash_mismatch",
                        seq=seq_hint,
                        line_number=line_number,
                        reason="stored leaf_hash does not match recomputed leaf hash",
                        details={
                            "expected_leaf_hash": recomputed_leaf,
                            "stored_leaf_hash": stored_leaf,
                        },
                    )
                )

            recomputed_entry_hash = compute_entry_hash(prev_entry_hash, recomputed_leaf)
            if stored_entry_hash is not None and stored_entry_hash != recomputed_entry_hash:
                anomalies.append(
                    ChainAnomaly(
                        kind="entry_hash_mismatch",
                        seq=seq_hint,
                        line_number=line_number,
                        reason="stored entry_hash does not match recomputed entry hash",
                        details={
                            "expected_entry_hash": recomputed_entry_hash,
                            "stored_entry_hash": stored_entry_hash,
                        },
                    )
                )

            expected_root = frontier.append(recomputed_leaf)
            stored_root = digest_values.get("merkle_root")
            if stored_root is not None and stored_root != expected_root:
                anomalies.append(
                    ChainAnomaly(
                        kind="merkle_root_mismatch",
                        seq=seq_hint,
                        line_number=line_number,
                        reason="stored merkle_root does not match recomputed Merkle root",
                        details={
                            "expected_merkle_root": expected_root,
                            "stored_merkle_root": stored_root,
                        },
                    )
                )

            expected_prev_hash = recomputed_entry_hash
            head_hash = recomputed_entry_hash
        elif stored_entry_hash is not None:
            expected_prev_hash = stored_entry_hash
            head_hash = stored_entry_hash

    final_root = frontier.root() if entry_count > 0 else EMPTY_TREE_ROOT
    return _build_report(
        entry_count=entry_count,
        merkle_root=final_root,
        anomalies=anomalies,
        genesis_hash=genesis_hash,
        head_hash=head_hash,
    )


def audit_chain_entries(
    entries: Sequence[LedgerEntry | Mapping[str, Any]],
    *,
    genesis_hash: str = GENESIS_HASH,
) -> ChainIntegrityAuditReportV1:
    """Audit an in-memory sequence of ledger entries for cryptographic integrity."""
    records: list[tuple[int | None, Any]] = [(None, item) for item in entries]
    return _audit_records(records, genesis_hash=genesis_hash)


def audit_chain_file(
    ledger_path: Path | str,
    *,
    genesis_hash: str = GENESIS_HASH,
    missing_ok: bool = False,
) -> ChainIntegrityAuditReportV1:
    """Audit a JSONL ledger file fail-closed for cryptographic integrity."""
    path = Path(ledger_path)
    if not path.exists():
        if missing_ok:
            return _build_report(
                entry_count=0,
                merkle_root=EMPTY_TREE_ROOT,
                anomalies=(),
                genesis_hash=genesis_hash,
                head_hash=genesis_hash,
            )
        return _build_report(
            entry_count=0,
            merkle_root=EMPTY_TREE_ROOT,
            anomalies=(
                ChainAnomaly(
                    kind="missing_file",
                    seq=None,
                    line_number=None,
                    reason=f"ledger file not found: {path.name}",
                    details={"filename": path.name},
                ),
            ),
            genesis_hash=genesis_hash,
            head_hash=genesis_hash,
        )

    records: list[tuple[int | None, Any]] = []
    initial_anomalies: list[ChainAnomaly] = []

    with path.open("rb") as fh:
        for line_number, raw_line in enumerate(fh, start=1):
            if not raw_line.strip():
                continue
            try:
                line_text = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                initial_anomalies.append(
                    ChainAnomaly(
                        kind="malformed_jsonl",
                        seq=None,
                        line_number=line_number,
                        reason=f"invalid UTF-8 at line {line_number}: {exc}",
                        details={"error": str(exc)},
                    )
                )
                continue
            try:
                decoded = json.loads(line_text)
            except (json.JSONDecodeError, ValueError) as exc:
                initial_anomalies.append(
                    ChainAnomaly(
                        kind="malformed_jsonl",
                        seq=None,
                        line_number=line_number,
                        reason=f"malformed JSON at line {line_number}: {exc}",
                        details={"error": str(exc)},
                    )
                )
                continue
            if not isinstance(decoded, dict):
                initial_anomalies.append(
                    ChainAnomaly(
                        kind="non_object_record",
                        seq=None,
                        line_number=line_number,
                        reason=(
                            f"expected JSON object at line {line_number}, "
                            f"got {type(decoded).__name__}"
                        ),
                        details={"type": type(decoded).__name__},
                    )
                )
                continue
            records.append((line_number, decoded))

    return _audit_records(
        records,
        genesis_hash=genesis_hash,
        initial_anomalies=initial_anomalies,
    )


def audit_chain_integrity(
    source: Path | str | Sequence[LedgerEntry | Mapping[str, Any]],
    *,
    genesis_hash: str = GENESIS_HASH,
    missing_ok: bool = False,
) -> ChainIntegrityAuditReportV1:
    """Audit either a JSONL ledger file path or an in-memory entry sequence."""
    if isinstance(source, (Path, str)):
        return audit_chain_file(
            source,
            genesis_hash=genesis_hash,
            missing_ok=missing_ok,
        )
    return audit_chain_entries(source, genesis_hash=genesis_hash)
