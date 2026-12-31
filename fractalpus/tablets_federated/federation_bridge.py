"""Consent-gated federation bridge for signed Domain Pack C5 tablet capsules.

Enforces ``fractalpus.federation_consent`` airgap, consent state, and peer
allowlist gates strictly BEFORE touching ``federation_dir``, writes capsules
atomically, re-verifies on import, and emits canonical provenance events to
``capability_ledger.jsonl`` via ``record_capability_event``.

Pure Python 3.10+ stdlib + internal Fractalpus imports. ``python -I`` safe.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.capability_discovery import record_capability_event
from fractalpus.federation_consent import (
    DEFAULT_FEDERATION_DIR_REL,
    ConsentRecord,
    canonicalize_repo_ref,
    load_consent_record,
)
from fractalpus.federation_v2.cross_repo_compounding_hub import CrossRepoCompoundingHub
from fractalpus.federation_v2.types import BucketAViolationError, IntegrityError
from fractalpus.tablets_federated.schema import (
    CANONICAL_PROVENANCES,
    CAPSULE_KIND,
    DomainPackTablet,
    SignedTabletCapsule,
    TabletBudgetError,
    TabletExportReceipt,
    TabletImportReceipt,
    TabletSchemaError,
    canonical_json_bytes,
    compute_capsule_id,
)
from fractalpus.tablets_federated.scrubber import scan_tablet_hygiene
from fractalpus.tablets_federated.signing import (
    TabletKeyring,
    TabletTrustPolicy,
    verify_tablet_capsule,
)

__all__ = [
    "DEFAULT_TABLETS_SUBDIR",
    "SMARTSCRIPT_CAPSULE_EXPORT_CAPABILITY_ID",
    "SMARTSCRIPT_CAPSULE_IMPORT_CAPABILITY_ID",
    "TABLET_EXPORT_CAPABILITY_ID",
    "TABLET_IMPORT_CAPABILITY_ID",
    "check_tablet_federation_consent",
    "export_signed_tablet",
    "export_smartscript_capsule",
    "import_signed_tablets",
    "import_smartscript_capsules_via_bridge",
]

TABLET_EXPORT_CAPABILITY_ID = "tablets_federated.export"
TABLET_IMPORT_CAPABILITY_ID = "tablets_federated.import"
SMARTSCRIPT_CAPSULE_EXPORT_CAPABILITY_ID = "tablets_federated.smartscript_capsule_export"
SMARTSCRIPT_CAPSULE_IMPORT_CAPABILITY_ID = "tablets_federated.smartscript_capsule_import"
DEFAULT_TABLETS_SUBDIR = "domain_pack_tablets"

_CAPSULE_ID_HEX_RE = re.compile(r"^sha256:([0-9a-f]{64})$")


def _elapsed_ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 3)


def _validate_provenance(provenance: str) -> str:
    if not isinstance(provenance, str) or provenance not in CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(CANONICAL_PROVENANCES)}"
        )
    return provenance


def _resolve_federation_dir(federation_dir: str | Path | None) -> Path:
    if federation_dir is not None:
        return Path(federation_dir)
    return Path.home() / DEFAULT_FEDERATION_DIR_REL


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Atomically write *data* to *dest* via same-dir tempfile + fsync + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=".tmp-",
            suffix=".json",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _record_ledger_pair(
    repo_root: str | Path,
    *,
    capability_id: str,
    provenance: str,
    detail: Mapping[str, Any],
) -> None:
    """Emit linked ``invoked`` + ``effective`` ledger events with canonical provenance."""
    canonical_prov = _validate_provenance(provenance)
    execution_id = f"tablet-{uuid.uuid4().hex[:16]}"
    payload_detail = dict(detail)
    invoked = record_capability_event(
        repo_root,
        stage="invoked",
        capability_id=capability_id,
        execution_id=execution_id,
        provenance=canonical_prov,
        detail=payload_detail,
    )
    parent_event_id = invoked.get("event_id") if isinstance(invoked, Mapping) else None
    record_capability_event(
        repo_root,
        stage="effective",
        capability_id=capability_id,
        execution_id=execution_id,
        parent_event_id=str(parent_event_id) if parent_event_id else None,
        provenance=canonical_prov,
        detail=payload_detail,
    )


def check_tablet_federation_consent(
    repo_root: str | Path,
    *,
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
) -> tuple[bool, str, ConsentRecord]:
    """Evaluate fail-closed airgap, consent, and peer allowlist gates."""
    record = load_consent_record(repo_root, global_consent_path=global_consent_path)
    if record.source == "airgap_override":
        return False, "airgap_blocked", record
    if record.consent_state != "granted":
        return False, f"consent_{record.consent_state}", record
    if not record.enabled:
        return False, "consent_disabled", record
    if record.scope == "selected_peer_repos":
        if peer_repo is None or not str(peer_repo).strip():
            return False, "peer_not_allowlisted", record
        peer_ref = canonicalize_repo_ref(peer_repo)
        allowed = {
            canonicalize_repo_ref(entry)
            for entry in record.allowed_peer_repos
            if str(entry).strip()
        }
        if not peer_ref or peer_ref not in allowed:
            return False, "peer_not_allowlisted", record
    return True, "ok", record


def export_signed_tablet(
    repo_root: str | Path,
    capsule: SignedTabletCapsule | Mapping[str, Any],
    *,
    trust_policy: TabletTrustPolicy | None = None,
    keyring: TabletKeyring | None = None,
    federation_dir: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    target_peer_repo: str | Path | None = None,
    provenance: str = "live_execution",
    record_ledger: bool = True,
    now_utc: str | None = None,
) -> TabletExportReceipt:
    """Gate consent, validate/scrub, and atomically export a signed tablet capsule."""
    canonical_prov = _validate_provenance(provenance)
    t0 = time.perf_counter()

    # Check consent BEFORE touching federation_dir.
    allowed, gate_reason, record = check_tablet_federation_consent(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=target_peer_repo,
    )
    if not allowed:
        return TabletExportReceipt(
            status="BLOCKED",
            reason=gate_reason,
            consent_state=record.consent_state,
            bytes_written=0,
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    # Parse capsule envelope.
    try:
        parsed = (
            capsule
            if isinstance(capsule, SignedTabletCapsule)
            else SignedTabletCapsule.from_dict(capsule)
        )
    except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
        return TabletExportReceipt(
            status="REJECTED",
            reason=f"malformed_capsule:{exc}",
            consent_state=record.consent_state,
            bytes_written=0,
            violations=(f"malformed_capsule:{exc}",),
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    if trust_policy is not None:
        vr = verify_tablet_capsule(
            parsed,
            trust_policy,
            keyring=keyring,
            now_utc=now_utc,
        )
        if not vr.valid:
            return TabletExportReceipt(
                status="REJECTED",
                reason=vr.reason,
                tablet_id=parsed.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=(vr.reason,),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
    else:
        if parsed.capsule_kind != CAPSULE_KIND:
            return TabletExportReceipt(
                status="REJECTED",
                reason="invalid_capsule_kind",
                tablet_id=parsed.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=("invalid_capsule_kind",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        try:
            expected_cid = compute_capsule_id(parsed.canonical_body())
        except TabletSchemaError as exc:
            return TabletExportReceipt(
                status="REJECTED",
                reason=f"canonicalization_error:{exc}",
                tablet_id=parsed.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=(f"canonicalization_error:{exc}",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        if parsed.capsule_id != expected_cid:
            return TabletExportReceipt(
                status="REJECTED",
                reason="capsule_id_mismatch",
                tablet_id=parsed.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=("capsule_id_mismatch",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        try:
            tablet = DomainPackTablet.from_dict(parsed.tablet)
        except (TabletBudgetError, TabletSchemaError, ValueError, TypeError, KeyError) as exc:
            return TabletExportReceipt(
                status="REJECTED",
                reason=f"invalid_tablet:{exc}",
                tablet_id=parsed.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=(f"invalid_tablet:{exc}",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        if parsed.tablet_id != tablet.tablet_id:
            return TabletExportReceipt(
                status="REJECTED",
                reason="tablet_id_mismatch",
                tablet_id=parsed.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=("tablet_id_mismatch",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        if parsed.domain_pack != tablet.domain_pack:
            return TabletExportReceipt(
                status="REJECTED",
                reason="domain_pack_mismatch",
                tablet_id=tablet.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=("domain_pack_mismatch",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        report = scan_tablet_hygiene(parsed.canonical_body())
        if not report.clean:
            codes = tuple(v.code for v in report.violations) or ("hygiene_violation",)
            return TabletExportReceipt(
                status="REJECTED",
                reason="hygiene_violation",
                tablet_id=tablet.tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=tablet.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=codes,
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )

    match = _CAPSULE_ID_HEX_RE.match(parsed.capsule_id)
    if match is None:
        return TabletExportReceipt(
            status="REJECTED",
            reason="invalid_capsule_id_format",
            tablet_id=parsed.tablet_id,
            capsule_id=parsed.capsule_id,
            domain_pack=parsed.domain_pack,
            consent_state=record.consent_state,
            bytes_written=0,
            violations=("invalid_capsule_id_format",),
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    sha256_hex = match.group(1)
    fed_dir = _resolve_federation_dir(federation_dir)
    dest = fed_dir / DEFAULT_TABLETS_SUBDIR / f"{sha256_hex}.json"
    payload_bytes = canonical_json_bytes(parsed.to_dict())
    _atomic_write_bytes(dest, payload_bytes)
    bytes_written = len(payload_bytes)

    if record_ledger:
        _record_ledger_pair(
            repo_root,
            capability_id=TABLET_EXPORT_CAPABILITY_ID,
            provenance=canonical_prov,
            detail={
                "capsule_id": parsed.capsule_id,
                "tablet_id": parsed.tablet_id,
                "domain_pack": parsed.domain_pack,
                "bytes_written": bytes_written,
                "consent_state": record.consent_state,
                "scope": record.scope,
            },
        )

    return TabletExportReceipt(
        status="EXPORTED",
        reason="ok",
        tablet_id=parsed.tablet_id,
        capsule_id=parsed.capsule_id,
        domain_pack=parsed.domain_pack,
        consent_state=record.consent_state,
        export_path=str(dest),
        bytes_written=bytes_written,
        violations=(),
        provenance=canonical_prov,
        latency_ms=_elapsed_ms(t0),
    )


def import_signed_tablets(
    repo_root: str | Path,
    *,
    trust_policy: TabletTrustPolicy,
    keyring: TabletKeyring | None = None,
    federation_dir: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    source_peer_repo: str | Path | None = None,
    domain_pack: str | None = None,
    provenance: str = "live_execution",
    record_ledger: bool = True,
    now_utc: str | None = None,
) -> TabletImportReceipt:
    """Gate consent, read local federation tablet directory, and verify every capsule."""
    canonical_prov = _validate_provenance(provenance)
    t0 = time.perf_counter()

    # Check consent BEFORE touching federation_dir.
    allowed, gate_reason, record = check_tablet_federation_consent(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=source_peer_repo,
    )
    if not allowed:
        return TabletImportReceipt(
            status="BLOCKED",
            reason=gate_reason,
            consent_state=record.consent_state,
            capsules=(),
            tablets=(),
            rejected=(),
            bytes_read=0,
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    fed_dir = _resolve_federation_dir(federation_dir)
    tablets_dir = fed_dir / DEFAULT_TABLETS_SUBDIR
    admitted_capsules: list[dict[str, Any]] = []
    admitted_tablets: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    bytes_read = 0

    if not tablets_dir.is_dir():
        result_reason = "no_tablets"
    else:
        result_reason = "ok"
        for path in sorted(tablets_dir.glob("*.json")):
            if not path.is_file():
                continue
            try:
                raw_bytes = path.read_bytes()
            except OSError as exc:
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": None,
                        "reason": f"read_error:{exc}",
                    }
                )
                continue
            bytes_read += len(raw_bytes)
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": None,
                        "reason": "invalid_json",
                    }
                )
                continue
            if not isinstance(data, Mapping):
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": None,
                        "reason": "invalid_capsule_type",
                    }
                )
                continue

            raw_cid = data.get("capsule_id") if isinstance(data.get("capsule_id"), str) else None
            vr = verify_tablet_capsule(
                data,
                trust_policy,
                keyring=keyring,
                now_utc=now_utc,
            )
            if not vr.valid:
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": raw_cid or (vr.capsule_id or None),
                        "reason": vr.reason,
                    }
                )
                continue

            parsed = SignedTabletCapsule.from_dict(data)
            if domain_pack is not None and parsed.domain_pack != domain_pack:
                continue

            admitted_capsules.append(parsed.to_dict())
            admitted_tablets.append(dict(parsed.tablet))

    if record_ledger:
        _record_ledger_pair(
            repo_root,
            capability_id=TABLET_IMPORT_CAPABILITY_ID,
            provenance=canonical_prov,
            detail={
                "admitted_count": len(admitted_capsules),
                "rejected_count": len(rejected),
                "bytes_read": bytes_read,
                "domain_pack_filter": domain_pack if domain_pack is not None else "all",
                "consent_state": record.consent_state,
                "scope": record.scope,
            },
        )

    return TabletImportReceipt(
        status="IMPORTED",
        reason=result_reason,
        consent_state=record.consent_state,
        capsules=tuple(admitted_capsules),
        tablets=tuple(admitted_tablets),
        rejected=tuple(rejected),
        bytes_read=bytes_read,
        provenance=canonical_prov,
        latency_ms=_elapsed_ms(t0),
    )


def export_smartscript_capsule(
    repo_root: str | Path,
    capsule_input: Mapping[str, Any],
    *,
    hub_dir: str | Path | None = None,
    federation_dir: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    target_peer_repo: str | Path | None = None,
    redact: bool = True,
    signing_key: str | None = None,
    forbidden_identifiers: tuple[str, ...] | list[str] = (),
    require_enrolled: bool = True,
    dry_run: bool = False,
    provenance: str = "live_execution",
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Gate consent and publish a SmartScript v2 capsule via CrossRepoCompoundingHub."""
    canonical_prov = _validate_provenance(provenance)
    t0 = time.perf_counter()

    # Check consent BEFORE touching hub/federation_dir.
    allowed, gate_reason, record = check_tablet_federation_consent(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=target_peer_repo,
    )
    if not allowed:
        return {
            "status": "BLOCKED",
            "reason": gate_reason,
            "consent_state": record.consent_state,
            "violations": (),
            "provenance": canonical_prov,
            "latency_ms": _elapsed_ms(t0),
        }

    target_hub = Path(hub_dir) if hub_dir is not None else _resolve_federation_dir(federation_dir)
    hub = CrossRepoCompoundingHub(hub_dir=target_hub)
    try:
        receipt = hub.publish_smartscript_capsule(
            repo_root,
            dict(capsule_input),
            redact=redact,
            signing_key=signing_key,
            forbidden_identifiers=forbidden_identifiers,
            require_enrolled=require_enrolled,
            dry_run=dry_run,
        )
    except BucketAViolationError as exc:
        return {
            "status": "REJECTED",
            "reason": "airlock_violation",
            "consent_state": record.consent_state,
            "violations": tuple(sorted({v.code for v in exc.violations})),
            "provenance": canonical_prov,
            "latency_ms": _elapsed_ms(t0),
        }
    except IntegrityError as exc:
        return {
            "status": "REJECTED",
            "reason": str(exc),
            "consent_state": record.consent_state,
            "violations": (str(exc),),
            "provenance": canonical_prov,
            "latency_ms": _elapsed_ms(t0),
        }

    if record_ledger:
        _record_ledger_pair(
            repo_root,
            capability_id=SMARTSCRIPT_CAPSULE_EXPORT_CAPABILITY_ID,
            provenance=canonical_prov,
            detail={
                "capsule_id": receipt.capsule_id,
                "capsule_kind": receipt.capsule_kind,
                "content_digest": receipt.content_digest,
                "consent_state": record.consent_state,
                "scope": record.scope,
            },
        )

    return {
        "status": "EXPORTED",
        "reason": "ok",
        "consent_state": record.consent_state,
        "receipt": receipt.to_dict(),
        "capsule_id": receipt.capsule_id,
        "content_digest": receipt.content_digest,
        "signature": receipt.signature,
        "redaction_summary": dict(receipt.redaction_summary),
        "violations": (),
        "provenance": canonical_prov,
        "latency_ms": _elapsed_ms(t0),
    }


def import_smartscript_capsules_via_bridge(
    repo_root: str | Path,
    *,
    hub_dir: str | Path | None = None,
    federation_dir: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    source_peer_repo: str | Path | None = None,
    kinds: tuple[str, ...] | list[str] | None = None,
    signing_key: str | None = None,
    forbidden_identifiers: tuple[str, ...] | list[str] = (),
    require_enrolled: bool = True,
    provenance: str = "live_execution",
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Gate consent and import SmartScript v2 capsules via CrossRepoCompoundingHub."""
    canonical_prov = _validate_provenance(provenance)
    t0 = time.perf_counter()

    # Check consent BEFORE touching hub/federation_dir.
    allowed, gate_reason, record = check_tablet_federation_consent(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=source_peer_repo,
    )
    if not allowed:
        return {
            "status": "BLOCKED",
            "reason": gate_reason,
            "consent_state": record.consent_state,
            "imported": (),
            "skipped_duplicate": (),
            "rejected_tampered": (),
            "rejected_violations": (),
            "total_scanned": 0,
            "provenance": canonical_prov,
            "latency_ms": _elapsed_ms(t0),
        }

    target_hub = Path(hub_dir) if hub_dir is not None else _resolve_federation_dir(federation_dir)
    try:
        report = CrossRepoCompoundingHub(hub_dir=target_hub).import_smartscript_capsules(
            repo_root,
            kinds=kinds,
            signing_key=signing_key,
            forbidden_identifiers=forbidden_identifiers,
            require_enrolled=require_enrolled,
        )
    except IntegrityError as exc:
        return {
            "status": "REJECTED",
            "reason": str(exc),
            "consent_state": record.consent_state,
            "imported": (),
            "skipped_duplicate": (),
            "rejected_tampered": (),
            "rejected_violations": (),
            "total_scanned": 0,
            "provenance": canonical_prov,
            "latency_ms": _elapsed_ms(t0),
        }

    if record_ledger:
        _record_ledger_pair(
            repo_root,
            capability_id=SMARTSCRIPT_CAPSULE_IMPORT_CAPABILITY_ID,
            provenance=canonical_prov,
            detail={
                "imported_count": len(report.imported),
                "rejected_tampered_count": len(report.rejected_tampered),
                "rejected_violations_count": len(report.rejected_violations),
                "consent_state": record.consent_state,
                "scope": record.scope,
            },
        )

    return {
        "status": "IMPORTED",
        "reason": "ok",
        "consent_state": record.consent_state,
        "imported": tuple(report.imported),
        "skipped_duplicate": tuple(report.skipped_duplicate),
        "rejected_tampered": tuple(report.rejected_tampered),
        "rejected_violations": tuple(report.rejected_violations),
        "total_scanned": report.total_scanned,
        "report": report.to_dict(),
        "provenance": canonical_prov,
        "latency_ms": _elapsed_ms(t0),
    }
