"""Deterministic, Replayable Hash-Chained Audit Bundle Exporter.

Emits pure-Python stdlib SHA-256 hash-chained run audit bundles into a target
directory containing:
- ``MANIFEST.json``: schema version, sorted file digests, RFC 6962 Merkle root,
  genesis hash, entry counts, and zero-intervention proof summary.
- ``INTERVENTION_LOG.jsonl``: hash-chained intervention/event log from GENESIS_HASH.
- ``TRAJECTORY_GRAPH.jsonl``: hash-chained DAG/trajectory nodes & edges from GENESIS_HASH.
- ``COST_LEDGER.json``: honest accounting summary with ``$0`` native/SmartScript share.

All exported records are validated fail-closed via ``validate_provenance_payload``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.ledger import (
    GENESIS_HASH,
    _inclusion_siblings,
    canonical_json_bytes,
    compute_entry_hash,
    compute_merkle_root,
    hash_leaf,
    scan_hard_privacy_rail,
    validate_provenance_payload,
)
from fractalpus.merkle_provenance.multi_tenant_audit_stream import (
    DIGEST_ALG_SHA384,
    MultiTenantAuditStream,
    validate_tenant_id,
)
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    hash_bytes,
    normalize_digest_alg,
)
from fractalpus.security.egress_redactor import redact_egress_text

AUDIT_BUNDLE_SCHEMA_VERSION: str = "1.0"
SIEM_MULTI_TENANT_BUNDLE_SCHEMA_VERSION: str = "1.0"
SIEM_MANIFEST_FILENAME: str = "SIEM_MANIFEST.json"
COMPLIANCE_BUNDLE_SCHEMA_VERSION: str = "2.0"
COMPLIANCE_BUNDLE_TYPE: str = "ComplianceAuditBundle"
COMPLIANCE_BUNDLE_CONTEXT: dict[str, Any] = {
    "@vocab": "https://schema.org/",
    "fp": "https://fractalpus.dev/compliance/v2#",
    "soc2": "https://fractalpus.dev/compliance/soc2#",
    "iso27001": "https://fractalpus.dev/compliance/iso27001#",
    "digest_alg": "fp:digestAlg",
    "merkle_root": "fp:merkleRoot",
    "leaf_hashes": "fp:leafHashes",
    "leaf_proofs": "fp:leafProofs",
    "control_mappings": "fp:controlMappings",
    "events": "fp:events",
    "exported_utc": "fp:exportedUtc",
}
DEFAULT_CONTROL_MAPPINGS: dict[str, dict[str, Any]] = {
    "SOC2:CC6": {
        "framework": "SOC2",
        "control_id": "CC6",
        "title": "Logical and Physical Access Controls",
        "categories": ["policy_decision"],
    },
    "SOC2:CC7": {
        "framework": "SOC2",
        "control_id": "CC7",
        "title": "System Operations and Change Monitoring",
        "categories": ["policy_decision", "wave_closeout"],
    },
    "SOC2:CC8": {
        "framework": "SOC2",
        "control_id": "CC8",
        "title": "Change Management",
        "categories": ["upgrade_receipt", "wave_closeout"],
    },
    "ISO27001:A.8": {
        "framework": "ISO27001",
        "control_id": "A.8",
        "title": "Technological Controls",
        "categories": ["policy_decision", "upgrade_receipt", "wave_closeout"],
    },
}

MANIFEST_FILENAME: str = "MANIFEST.json"
INTERVENTION_LOG_FILENAME: str = "INTERVENTION_LOG.jsonl"
TRAJECTORY_GRAPH_FILENAME: str = "TRAJECTORY_GRAPH.jsonl"
COST_LEDGER_FILENAME: str = "COST_LEDGER.json"

REQUIRED_BUNDLE_FILES: tuple[str, ...] = (
    COST_LEDGER_FILENAME,
    INTERVENTION_LOG_FILENAME,
    MANIFEST_FILENAME,
    TRAJECTORY_GRAPH_FILENAME,
)

CONTENT_BUNDLE_FILES: tuple[str, ...] = (
    COST_LEDGER_FILENAME,
    INTERVENTION_LOG_FILENAME,
    TRAJECTORY_GRAPH_FILENAME,
)

HUMAN_INTERVENTION_ACTOR_TYPES: frozenset[str] = frozenset({"human", "user", "operator"})
HUMAN_INTERVENTION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "human_intervention",
        "manual_override",
        "operator_intervention",
        "user_intervention",
    }
)


def is_human_intervention_event(record: Mapping[str, Any]) -> bool:
    """Return True iff *record* represents a human intervention during a trial."""
    if bool(record.get("is_human_intervention")):
        return True
    event_type = str(record.get("event_type", "")).strip().lower()
    if event_type in HUMAN_INTERVENTION_EVENT_TYPES:
        return True
    actor_type = str(record.get("actor_type", "")).strip().lower()
    return actor_type in HUMAN_INTERVENTION_ACTOR_TYPES


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_chained_jsonl_lines(
    records: Sequence[Mapping[str, Any]],
) -> tuple[bytes, int, list[dict[str, Any]]]:
    """Serialize *records* into a deterministic SHA-256 hash-chained JSONL byte stream."""
    prev_entry_hash = GENESIS_HASH
    lines: list[bytes] = []
    entries: list[dict[str, Any]] = []

    for seq, raw_record in enumerate(records):
        if not isinstance(raw_record, Mapping):
            raise TypeError(
                f"Expected mapping for bundle record at seq {seq}, got {type(raw_record).__name__}"
            )
        record = dict(raw_record)
        validate_provenance_payload(record)

        core = {
            "seq": seq,
            "prev_entry_hash": prev_entry_hash,
            "payload": record,
        }
        leaf_hash = hash_leaf(core)
        entry_hash = compute_entry_hash(prev_entry_hash, leaf_hash)
        entry = {
            **core,
            "leaf_hash": leaf_hash,
            "entry_hash": entry_hash,
        }
        entries.append(entry)
        lines.append(canonical_json_bytes(entry) + b"\n")
        prev_entry_hash = entry_hash

    return b"".join(lines), len(entries), entries


def _build_cost_ledger(cost_summary: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build a canonical, validated COST_LEDGER.json payload."""
    raw = dict(cost_summary) if cost_summary is not None else {}
    validate_provenance_payload(raw)

    total_cost_usd = float(raw.get("total_cost_usd", 0.0))
    paid_cost_usd = float(raw.get("paid_cost_usd", total_cost_usd))
    native_smartscript_count = int(raw.get("native_smartscript_count", 0))
    paid_call_count = int(raw.get("paid_call_count", 0))
    total_calls = int(raw.get("total_calls", native_smartscript_count + paid_call_count))

    if total_cost_usd < 0.0 or paid_cost_usd < 0.0:
        raise ValueError("Cost totals must be non-negative")
    if native_smartscript_count < 0 or paid_call_count < 0 or total_calls < 0:
        raise ValueError("Call counts must be non-negative")

    if "zero_cost_share" in raw:
        zero_cost_share = float(raw["zero_cost_share"])
    elif total_calls > 0:
        zero_cost_share = native_smartscript_count / total_calls
    else:
        zero_cost_share = 1.0 if total_cost_usd == 0.0 else 0.0

    if not (0.0 <= zero_cost_share <= 1.0):
        raise ValueError(f"zero_cost_share must be within [0.0, 1.0], got {zero_cost_share}")

    breakdown = raw.get("breakdown", {})
    if not isinstance(breakdown, Mapping):
        raise TypeError("COST_LEDGER breakdown must be a mapping")

    ledger: dict[str, Any] = {
        "schema_version": AUDIT_BUNDLE_SCHEMA_VERSION,
        "total_cost_usd": round(total_cost_usd, 12),
        "paid_cost_usd": round(paid_cost_usd, 12),
        "native_smartscript_count": native_smartscript_count,
        "paid_call_count": paid_call_count,
        "total_calls": total_calls,
        "zero_cost_share": round(zero_cost_share, 12),
        "breakdown": dict(breakdown),
    }
    validate_provenance_payload(ledger)
    return ledger


def compute_bundle_merkle_root(file_digests: Mapping[str, str]) -> str:
    """Compute the RFC 6962 Merkle root over sorted ``(filename, sha256)`` pairs."""
    leaf_hashes = [
        hash_leaf({"file": name, "sha256": file_digests[name]})
        for name in sorted(file_digests.keys())
    ]
    return compute_merkle_root(leaf_hashes)


@dataclass(frozen=True)
class AuditBundleExportResult:
    """Summary returned after exporting a deterministic audit bundle."""

    bundle_dir: Path
    manifest: dict[str, Any]
    bundle_merkle_root: str
    file_digests: dict[str, str]
    human_interventions_during_trial: int
    zero_intervention_proof: bool


def export_audit_bundle(
    target_dir: Path | str,
    *,
    interventions: Sequence[Mapping[str, Any]] = (),
    trajectory_nodes: Sequence[Mapping[str, Any]] = (),
    cost_summary: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> AuditBundleExportResult:
    """Export a deterministic, hash-chained audit bundle into *target_dir*.

    Raises ``ReceiptPrivacyError`` if any record or metadata value violates the
    Hard Privacy Rail (secrets, credentials, or machine-local user paths).
    """
    out_dir = Path(target_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    intervention_bytes, intervention_count, intervention_entries = _build_chained_jsonl_lines(
        interventions
    )
    trajectory_bytes, trajectory_node_count, _ = _build_chained_jsonl_lines(trajectory_nodes)
    cost_ledger = _build_cost_ledger(cost_summary)
    cost_ledger_bytes = canonical_json_bytes(cost_ledger) + b"\n"

    human_interventions = sum(
        1 for entry in intervention_entries if is_human_intervention_event(entry["payload"])
    )
    zero_intervention_proof = human_interventions == 0

    meta_dict = dict(metadata) if metadata is not None else {}
    validate_provenance_payload(meta_dict)

    file_bytes_map: dict[str, bytes] = {
        COST_LEDGER_FILENAME: cost_ledger_bytes,
        INTERVENTION_LOG_FILENAME: intervention_bytes,
        TRAJECTORY_GRAPH_FILENAME: trajectory_bytes,
    }
    file_digests: dict[str, str] = {
        name: _sha256_bytes(file_bytes_map[name]) for name in sorted(file_bytes_map.keys())
    }
    bundle_merkle_root = compute_bundle_merkle_root(file_digests)

    manifest: dict[str, Any] = {
        "schema_version": AUDIT_BUNDLE_SCHEMA_VERSION,
        "genesis_hash": GENESIS_HASH,
        "files": sorted(file_digests.keys()),
        "file_digests": file_digests,
        "bundle_merkle_root": bundle_merkle_root,
        "intervention_count": intervention_count,
        "trajectory_node_count": trajectory_node_count,
        "human_interventions_during_trial": human_interventions,
        "zero_intervention_proof": zero_intervention_proof,
        "metadata": meta_dict,
    }
    validate_provenance_payload(manifest)
    manifest_bytes = canonical_json_bytes(manifest) + b"\n"

    for name, data in file_bytes_map.items():
        (out_dir / name).write_bytes(data)
    (out_dir / MANIFEST_FILENAME).write_bytes(manifest_bytes)

    return AuditBundleExportResult(
        bundle_dir=out_dir,
        manifest=manifest,
        bundle_merkle_root=bundle_merkle_root,
        file_digests=file_digests,
        human_interventions_during_trial=human_interventions,
        zero_intervention_proof=zero_intervention_proof,
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _redact_value_recursive(value: Any) -> Any:
    """Recursively redact strings in nested structures via Bucket-A egress redaction."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_egress_text(value, fail_closed=True).redacted_text
    if isinstance(value, Mapping):
        return {
            (
                redact_egress_text(str(k), fail_closed=True).redacted_text
                if isinstance(k, str)
                else k
            ): _redact_value_recursive(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value_recursive(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value_recursive(item) for item in value]
    return redact_egress_text(str(value), fail_closed=True).redacted_text


def _default_controls_for_category(category: str) -> list[str]:
    matched = [
        control_id
        for control_id, spec in DEFAULT_CONTROL_MAPPINGS.items()
        if category in spec.get("categories", ())
    ]
    return matched if matched else ["ISO27001:A.8"]


def _normalize_compliance_event(
    raw: Mapping[str, Any],
    *,
    default_category: str,
    fallback_timestamp: str,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise TypeError(f"Compliance event must be a mapping, got {type(raw).__name__}")
    redacted = _redact_value_recursive(dict(raw))
    category = str(redacted.get("category") or default_category)
    timestamp = str(
        redacted.get("timestamp_utc") or redacted.get("timestamp") or fallback_timestamp
    )
    redacted["category"] = category
    redacted["timestamp_utc"] = timestamp
    if "control_ids" not in redacted or not redacted["control_ids"]:
        redacted["control_ids"] = _default_controls_for_category(category)
    return redacted


def export_compliance_bundle(
    events: Sequence[Mapping[str, Any]] = (),
    *,
    policy_decisions: Sequence[Mapping[str, Any]] = (),
    upgrade_receipts: Sequence[Mapping[str, Any]] = (),
    wave_closeout_hashes: Sequence[Mapping[str, Any]] = (),
    digest_alg: str = DEFAULT_DIGEST_ALG,
    control_mappings: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    output_path: Path | str | None = None,
    exported_utc: str | None = None,
) -> dict[str, Any]:
    """Export a canonical JSON-LD CNSA 2.0 Merkle compliance audit bundle.

    Applies recursive Bucket-A egress redaction to every event string BEFORE
    computing Merkle leaf hashes, and verifies zero privacy-rail violations.
    """
    alg = normalize_digest_alg(digest_alg)
    bundle_timestamp = exported_utc or _utc_now_iso()

    normalized_events: list[dict[str, Any]] = []
    for item in policy_decisions:
        normalized_events.append(
            _normalize_compliance_event(
                item, default_category="policy_decision", fallback_timestamp=bundle_timestamp
            )
        )
    for item in upgrade_receipts:
        normalized_events.append(
            _normalize_compliance_event(
                item, default_category="upgrade_receipt", fallback_timestamp=bundle_timestamp
            )
        )
    for item in wave_closeout_hashes:
        normalized_events.append(
            _normalize_compliance_event(
                item, default_category="wave_closeout", fallback_timestamp=bundle_timestamp
            )
        )
    for item in events:
        normalized_events.append(
            _normalize_compliance_event(
                item, default_category="audit_event", fallback_timestamp=bundle_timestamp
            )
        )

    leaf_hashes = [hash_leaf(event, digest_alg=alg) for event in normalized_events]
    merkle_root = compute_merkle_root(leaf_hashes, digest_alg=alg)
    tree_size = len(leaf_hashes)

    leaf_proofs: list[dict[str, Any]] = []
    for seq in range(tree_size):
        siblings = _inclusion_siblings(seq, leaf_hashes, digest_alg=alg)
        leaf_proofs.append(
            {
                "seq": seq,
                "tree_size": tree_size,
                "leaf_hash": leaf_hashes[seq],
                "siblings": [[side, digest] for side, digest in siblings],
                "merkle_root": merkle_root,
                "digest_alg": alg,
            }
        )

    mappings = (
        _redact_value_recursive(dict(control_mappings))
        if control_mappings is not None
        else dict(DEFAULT_CONTROL_MAPPINGS)
    )

    bundle: dict[str, Any] = {
        "@context": dict(COMPLIANCE_BUNDLE_CONTEXT),
        "@type": COMPLIANCE_BUNDLE_TYPE,
        "schema_version": COMPLIANCE_BUNDLE_SCHEMA_VERSION,
        "digest_alg": alg,
        "control_mappings": mappings,
        "events": normalized_events,
        "merkle_root": merkle_root,
        "leaf_hashes": leaf_hashes,
        "leaf_proofs": leaf_proofs,
        "exported_utc": bundle_timestamp,
    }
    if metadata is not None:
        bundle["metadata"] = _redact_value_recursive(dict(metadata))

    violations = scan_hard_privacy_rail(bundle)
    if violations:
        raise ReceiptPrivacyError("; ".join(violations))

    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(canonical_json_bytes(bundle) + b"\n")

    return bundle


@dataclass(frozen=True)
class ComplianceBundleVerificationResult:
    """Offline verification result for a JSON-LD CNSA 2.0 compliance audit bundle."""

    valid: bool
    root_matched: bool
    pii_clean: bool
    reason: str
    details: dict[str, Any] = field(default_factory=dict)
    schema_version: str | None = None
    digest_alg: str | None = None
    merkle_root: str | None = None
    recomputed_merkle_root: str | None = None
    event_count: int = 0


def verify_compliance_audit_bundle(
    bundle_path: Path | str | Mapping[str, Any],
) -> ComplianceBundleVerificationResult:
    """Verify a JSON-LD CNSA 2.0 compliance audit bundle completely offline.

    Accepts a JSON/JSON-LD file path or an in-memory mapping. Fails closed on
    missing/corrupt input, schema/type mismatches, privacy-rail violations,
    non-monotonic timestamps, weak digest algorithms, and Merkle root or
    inclusion-proof tampering. Never mutates the input bundle or file.
    """
    if isinstance(bundle_path, (Path, str)):
        path = Path(bundle_path)
        if not path.is_file():
            return ComplianceBundleVerificationResult(
                valid=False,
                root_matched=False,
                pii_clean=False,
                reason=f"compliance bundle file not found: {path.name}",
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return ComplianceBundleVerificationResult(
                valid=False,
                root_matched=False,
                pii_clean=False,
                reason=f"corrupt compliance bundle JSON: {exc}",
            )
        if not isinstance(loaded, Mapping):
            return ComplianceBundleVerificationResult(
                valid=False,
                root_matched=False,
                pii_clean=False,
                reason="compliance bundle JSON must be an object",
            )
        bundle: Mapping[str, Any] = loaded
    elif isinstance(bundle_path, Mapping):
        bundle = bundle_path
    else:
        return ComplianceBundleVerificationResult(
            valid=False,
            root_matched=False,
            pii_clean=False,
            reason=f"expected mapping or path, got {type(bundle_path).__name__}",
        )

    actual_version = bundle.get("schema_version")
    if actual_version != COMPLIANCE_BUNDLE_SCHEMA_VERSION:
        return ComplianceBundleVerificationResult(
            valid=False,
            root_matched=False,
            pii_clean=True,
            reason="schema_version_mismatch",
            details={
                "expected": COMPLIANCE_BUNDLE_SCHEMA_VERSION,
                "actual": actual_version,
            },
            schema_version=str(actual_version) if actual_version is not None else None,
        )

    actual_type = bundle.get("@type")
    if actual_type != COMPLIANCE_BUNDLE_TYPE:
        return ComplianceBundleVerificationResult(
            valid=False,
            root_matched=False,
            pii_clean=True,
            reason="bundle_type_mismatch",
            details={
                "expected": COMPLIANCE_BUNDLE_TYPE,
                "actual": actual_type,
            },
            schema_version=COMPLIANCE_BUNDLE_SCHEMA_VERSION,
        )

    from fractalpus.merkle_provenance.verifier import verify_compliance_bundle

    res = verify_compliance_bundle(bundle)
    details = dict(res.details)
    events = bundle.get("events")
    event_count = len(events) if isinstance(events, list) else 0
    raw_alg = bundle.get("digest_alg")
    digest_alg = str(raw_alg) if raw_alg is not None else None
    raw_root = bundle.get("merkle_root")
    merkle_root = str(raw_root) if raw_root is not None else None

    if res.valid:
        recomputed_root = details.get("merkle_root")
        return ComplianceBundleVerificationResult(
            valid=True,
            root_matched=True,
            pii_clean=True,
            reason="ok",
            details=details,
            schema_version=COMPLIANCE_BUNDLE_SCHEMA_VERSION,
            digest_alg=str(details.get("digest_alg", digest_alg)),
            merkle_root=merkle_root,
            recomputed_merkle_root=(
                str(recomputed_root) if recomputed_root is not None else None
            ),
            event_count=int(details.get("event_count", event_count)),
        )

    if res.reason == "privacy_rail_violation":
        return ComplianceBundleVerificationResult(
            valid=False,
            root_matched=False,
            pii_clean=False,
            reason="privacy_rail_violation",
            details=details,
            schema_version=COMPLIANCE_BUNDLE_SCHEMA_VERSION,
            digest_alg=digest_alg,
            merkle_root=merkle_root,
            event_count=event_count,
        )

    if res.reason == "merkle_root_mismatch" or res.reason.startswith(
        "inclusion_proof_invalid"
    ):
        computed_root = details.get("computed_root")
        return ComplianceBundleVerificationResult(
            valid=False,
            root_matched=False,
            pii_clean=True,
            reason=res.reason,
            details=details,
            schema_version=COMPLIANCE_BUNDLE_SCHEMA_VERSION,
            digest_alg=digest_alg,
            merkle_root=merkle_root,
            recomputed_merkle_root=(
                str(computed_root) if computed_root is not None else None
            ),
            event_count=event_count,
        )

    return ComplianceBundleVerificationResult(
        valid=False,
        root_matched=False,
        pii_clean=True,
        reason=res.reason,
        details=details,
        schema_version=COMPLIANCE_BUNDLE_SCHEMA_VERSION,
        digest_alg=digest_alg,
        merkle_root=merkle_root,
        event_count=event_count,
    )


def export_multi_tenant_siem_bundle(
    stream: MultiTenantAuditStream,
    tenant_ids: Sequence[str],
    output_dir: Path | str,
    *,
    source: str = "fractalpus.multi_tenant_audit_stream",
) -> dict[str, Any]:
    """Verify and export isolated SIEM-ready NDJSON bundles for *tenant_ids*.

    Verifies every requested tenant stream fail-closed BEFORE writing any files
    to *output_dir*. Each tenant is exported into its own isolated NDJSON file
    under ``<output_dir>/siem/<tenant_id>.siem.ndjson``.
    """
    if not isinstance(stream, MultiTenantAuditStream):
        raise TypeError(
            f"stream must be a MultiTenantAuditStream, got {type(stream).__name__}"
        )
    if not tenant_ids:
        raise ValueError("tenant_ids must be non-empty")

    ordered_tenants: list[str] = []
    seen: set[str] = set()
    for raw_tid in tenant_ids:
        tid = validate_tenant_id(raw_tid)
        if tid in seen:
            raise ValueError(f"Duplicate tenant_id in SIEM export: {tid!r}")
        seen.add(tid)
        ordered_tenants.append(tid)

    # Verify and render every requested tenant BEFORE touching output_dir.
    prepared: list[tuple[str, str, dict[str, Any]]] = []
    for tid in ordered_tenants:
        ndjson_text, verdict = stream.export_tenant_siem_ndjson(tid, source=source)
        if not verdict.valid:
            raise ValueError(f"Tenant stream {tid!r} failed verification: {verdict.reason}")
        siem_bytes = ndjson_text.encode("utf-8")
        rel_path = f"siem/{tid}.siem.ndjson"
        prepared.append(
            (
                tid,
                ndjson_text,
                {
                    "tenant_id": tid,
                    "digest_alg": DIGEST_ALG_SHA384,
                    "record_count": verdict.record_count,
                    "merkle_root": verdict.merkle_root,
                    "chain_tip_sha384": verdict.chain_tip_sha384,
                    "siem_file": rel_path,
                    "siem_sha384": hash_bytes(siem_bytes, alg=DIGEST_ALG_SHA384),
                },
            )
        )

    tenant_leaf_hashes = [
        hash_leaf(
            {
                "tenant_id": meta["tenant_id"],
                "merkle_root": meta["merkle_root"],
                "siem_sha384": meta["siem_sha384"],
            },
            digest_alg=DIGEST_ALG_SHA384,
        )
        for _, _, meta in sorted(prepared, key=lambda item: item[0])
    ]
    bundle_merkle_root = compute_merkle_root(tenant_leaf_hashes, digest_alg=DIGEST_ALG_SHA384)

    manifest: dict[str, Any] = {
        "schema_version": SIEM_MULTI_TENANT_BUNDLE_SCHEMA_VERSION,
        "digest_alg": DIGEST_ALG_SHA384,
        "source": source,
        "tenant_count": len(prepared),
        "tenants": {meta["tenant_id"]: meta for _, _, meta in sorted(prepared, key=lambda i: i[0])},
        "bundle_merkle_root": bundle_merkle_root,
    }
    violations = scan_hard_privacy_rail(manifest)
    if violations:
        raise ReceiptPrivacyError("; ".join(violations))

    out_root = Path(output_dir).resolve()
    siem_dir = (out_root / "siem").resolve()
    if not siem_dir.is_relative_to(out_root):
        raise ValueError("siem output directory escapes output_dir")
    siem_dir.mkdir(parents=True, exist_ok=True)

    for tid, ndjson_text, _ in prepared:
        target = (siem_dir / f"{tid}.siem.ndjson").resolve()
        if not target.is_relative_to(siem_dir):
            raise ValueError(f"SIEM export path escapes output_dir for {tid!r}")
        target.write_text(ndjson_text, encoding="utf-8", newline="\n")

    manifest_path = out_root / SIEM_MANIFEST_FILENAME
    manifest_path.write_bytes(canonical_json_bytes(manifest) + b"\n")
    return manifest
