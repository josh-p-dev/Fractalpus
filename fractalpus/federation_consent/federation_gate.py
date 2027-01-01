"""Consent-gated, fail-closed federation capsule export and import gate.

Pure Python 3.10+ standard library only, ``python -I`` safe, zero network calls.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.capability_discovery import record_capability_event
from fractalpus.federation_consent.capsule_guard import (
    validate_proof_carrying_capsule,
    verify_federation_capsule,
)
from fractalpus.federation_consent.consent_store import (
    DEFAULT_FEDERATION_DIR_REL,
    ConsentRecord,
    canonicalize_repo_ref,
    load_consent_record,
)
from fractalpus.federation_consent.receipt_airlock import (
    is_airlock_receipt,
    verify_airlock_receipt,
)
from fractalpus.security.smartscript_share_consent import (
    verify_verbatim_smartscript_share_consent,
)

__all__ = [
    "ConsentGatedFederation",
    "FederationBoundaryStatus",
    "FederationImportResult",
    "FederationTransferReceipt",
]

FEDERATION_CAPABILITY_EXPORT: str = "federation.capsule.export"
FEDERATION_CAPABILITY_IMPORT: str = "federation.capsule.import"


@dataclass(frozen=True)
class FederationBoundaryStatus:
    """Result of checking the fail-closed federation consent boundary."""

    allowed: bool
    reason: str
    consent_state: str
    scope: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "consent_state": self.consent_state,
            "scope": self.scope,
            "source": self.source,
        }


@dataclass(frozen=True)
class FederationTransferReceipt:
    """Receipt returned by :meth:`ConsentGatedFederation.export_capsule`."""

    status: str
    reason: str
    capsule_id: str | None = None
    merkle_leaf_hash: str | None = None
    consent_state: str = "unasked"
    bytes_written: int = 0
    violations: tuple[str, ...] = ()
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "capsule_id": self.capsule_id,
            "merkle_leaf_hash": self.merkle_leaf_hash,
            "consent_state": self.consent_state,
            "bytes_written": self.bytes_written,
            "violations": list(self.violations),
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class FederationImportResult:
    """Result returned by :meth:`ConsentGatedFederation.import_capsules`."""

    status: str
    reason: str
    consent_state: str = "unasked"
    capsules: tuple[dict[str, Any], ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()
    bytes_read: int = 0
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "consent_state": self.consent_state,
            "capsules": [dict(c) for c in self.capsules],
            "rejected": [dict(r) for r in self.rejected],
            "bytes_read": self.bytes_read,
            "latency_ms": self.latency_ms,
        }


def _elapsed_ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 3)


def _resolve_federation_dir(federation_dir: str | Path | None) -> Path:
    if federation_dir is not None:
        return Path(federation_dir)
    return Path.home() / DEFAULT_FEDERATION_DIR_REL


def _safe_allowed_peer_refs(raw_allowed: Any) -> set[str]:
    """Return canonicalized peer repo refs from a valid iterable of non-empty strings."""
    if not isinstance(raw_allowed, (list, tuple, set, frozenset)):
        return set()
    refs: set[str] = set()
    for entry in raw_allowed:
        if not isinstance(entry, str) or not entry.strip():
            continue
        canon = canonicalize_repo_ref(entry)
        if canon:
            refs.add(canon)
    return refs


def _check_consent_and_peer(
    record: ConsentRecord,
    peer_repo: str | Path | None,
) -> tuple[bool, str]:
    """Fail-closed consent, airgap, and peer allowlist check."""
    if record is None or not isinstance(record, ConsentRecord):
        return False, "consent_missing"

    if record.source == "airgap_override":
        return False, "airgap_blocked"

    if (
        not isinstance(record.consent_state, str)
        or record.consent_state != "granted"
        or record.enabled is not True
    ):
        state = record.consent_state if isinstance(record.consent_state, str) else "invalid"
        return False, f"consent_{state}"

    if not isinstance(record.scope, str) or not record.scope.strip():
        return False, "invalid_consent_scope"

    if record.scope == "selected_peer_repos":
        if peer_repo is None or not str(peer_repo).strip():
            return False, "peer_not_allowlisted"
        peer_ref = canonicalize_repo_ref(peer_repo)
        allowed = _safe_allowed_peer_refs(record.allowed_peer_repos)
        if not peer_ref or peer_ref not in allowed:
            return False, "peer_not_allowlisted"

    return True, "ok"


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Atomically write *data* to *dest* using same-dir tempfile + fsync + replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=".tmp-",
            suffix=".json",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, dest)
    except Exception:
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
    provenance: dict[str, Any],
) -> None:
    """Record ``invoked`` and ``effective`` capability ledger events cleanly."""
    execution_id = f"fed-{uuid.uuid4().hex[:16]}"
    invoked = record_capability_event(
        repo_root,
        stage="invoked",
        capability_id=capability_id,
        execution_id=execution_id,
        provenance="live_execution",
        detail=dict(provenance),
    )
    parent_event_id = invoked.get("event_id") if isinstance(invoked, Mapping) else None
    record_capability_event(
        repo_root,
        stage="effective",
        capability_id=capability_id,
        execution_id=execution_id,
        parent_event_id=str(parent_event_id) if parent_event_id else None,
        provenance="live_execution",
        detail=dict(provenance),
    )


def _persist_verified_capsule(
    repo_root: str | Path,
    capsule: Mapping[str, Any],
    *,
    boundary: FederationBoundaryStatus,
    federation_dir: str | Path | None,
    payload_sha256: str,
    record_ledger: bool,
    t0: float,
) -> FederationTransferReceipt:
    """Atomically write an already-verified capsule and emit capability ledger events."""
    capsule_id = str(capsule["capsule_id"])
    sha256_hex = capsule_id.split(":", 1)[1] if capsule_id.startswith("sha256:") else payload_sha256
    merkle_leaf_hash = str(capsule["merkle_leaf_hash"])
    fed_dir = _resolve_federation_dir(federation_dir)
    dest = fed_dir / "capsules" / f"{sha256_hex}.json"

    raw_bytes = json.dumps(
        dict(capsule),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    _atomic_write_bytes(dest, raw_bytes)
    bytes_written = len(raw_bytes)

    if record_ledger:
        _record_ledger_pair(
            repo_root,
            capability_id=FEDERATION_CAPABILITY_EXPORT,
            provenance={
                "capsule_id": capsule_id,
                "capsule_kind": str(capsule["kind"]),
                "merkle_leaf_hash": merkle_leaf_hash,
                "bytes_written": bytes_written,
                "consent_state": boundary.consent_state,
                "scope": boundary.scope,
            },
        )

    return FederationTransferReceipt(
        status="EXPORTED",
        reason="ok",
        capsule_id=capsule_id,
        merkle_leaf_hash=merkle_leaf_hash,
        consent_state=boundary.consent_state,
        bytes_written=bytes_written,
        violations=(),
        latency_ms=_elapsed_ms(t0),
    )


class ConsentGatedFederation:
    """Fail-closed gate for cross-repo federation capsule export and import."""

    def check_consent_boundary(
        self,
        repo_root: str | Path,
        *,
        global_consent_path: str | Path | None = None,
        peer_repo: str | Path | None = None,
        consent_receipt: Mapping[str, Any] | None = None,
        source_repo_name: str | None = None,
        pack_sha256: str | None = None,
        payload: Any = None,
        source_is_private: bool = False,
        bypass_flags: Sequence[str] = (),
    ) -> FederationBoundaryStatus:
        """Enforce fail-closed consent, airgap, and peer allowlist with zero disk writes."""
        record = load_consent_record(repo_root, global_consent_path=global_consent_path)
        allowed, reason = _check_consent_and_peer(record, peer_repo)
        if allowed and is_airlock_receipt(consent_receipt):
            verdict = verify_airlock_receipt(
                consent_receipt,
                expected_source_repo=source_repo_name or Path(repo_root).name,
                expected_target_repo=str(peer_repo) if peer_repo is not None else None,
            )
            if not verdict.allowed:
                allowed, reason = False, verdict.reason
        elif allowed and (consent_receipt is not None or bypass_flags):
            ok, share_reason = verify_verbatim_smartscript_share_consent(
                consent_receipt,
                source_repo_name=source_repo_name or Path(repo_root).name,
                target_repo=str(peer_repo or ""),
                pack_sha256=pack_sha256 or "",
                payload=payload,
                source_is_private=source_is_private,
                bypass_flags=bypass_flags,
            )
            if not ok:
                allowed, reason = False, share_reason
        return FederationBoundaryStatus(
            allowed=allowed,
            reason=reason,
            consent_state=record.consent_state,
            scope=record.scope,
            source=record.source,
        )

    def export_capsule(
        self,
        repo_root: str | Path,
        capsule: Mapping[str, Any],
        *,
        federation_dir: str | Path | None = None,
        global_consent_path: str | Path | None = None,
        target_peer_repo: str | Path | None = None,
        record_ledger: bool = True,
    ) -> FederationTransferReceipt:
        """Verify consent, peer allowlist, integrity, and privacy before exporting."""
        t0 = time.perf_counter()

        # 1-4. Consent, airgap override, and peer allowlist BEFORE any federation_dir touch.
        boundary = self.check_consent_boundary(
            repo_root,
            global_consent_path=global_consent_path,
            peer_repo=target_peer_repo,
        )
        if not boundary.allowed:
            return FederationTransferReceipt(
                status="BLOCKED",
                reason=boundary.reason,
                consent_state=boundary.consent_state,
                bytes_written=0,
                latency_ms=_elapsed_ms(t0),
            )

        # 5. Integrity and Hard Privacy Rail verification BEFORE any disk touch.
        ok, verify_reason, report = verify_federation_capsule(capsule)
        if not ok:
            violations = report.violations if report.violations else (verify_reason,)
            return FederationTransferReceipt(
                status="REJECTED",
                reason="privacy_or_integrity_violation",
                capsule_id=(
                    str(capsule.get("capsule_id"))
                    if isinstance(capsule, Mapping) and isinstance(capsule.get("capsule_id"), str)
                    else None
                ),
                merkle_leaf_hash=report.merkle_leaf_hash or None,
                consent_state=boundary.consent_state,
                bytes_written=0,
                violations=violations,
                latency_ms=_elapsed_ms(t0),
            )

        # 6. All gates passed: atomically write capsule and record capability ledger events.
        return _persist_verified_capsule(
            repo_root,
            capsule,
            boundary=boundary,
            federation_dir=federation_dir,
            payload_sha256=report.payload_sha256,
            record_ledger=record_ledger,
            t0=t0,
        )

    def export_proof_carrying_capsule(
        self,
        repo_root: str | Path,
        capsule: Mapping[str, Any],
        *,
        federation_dir: str | Path | None = None,
        global_consent_path: str | Path | None = None,
        target_peer_repo: str | Path | None = None,
        forbidden_usernames: Sequence[str] = (),
        forbidden_slugs: Sequence[str] = (),
        record_ledger: bool = True,
    ) -> FederationTransferReceipt:
        """Verify consent boundary and ProofCarryingCapsule contract before exporting."""
        t0 = time.perf_counter()

        boundary = self.check_consent_boundary(
            repo_root,
            global_consent_path=global_consent_path,
            peer_repo=target_peer_repo,
        )
        if not boundary.allowed:
            return FederationTransferReceipt(
                status="BLOCKED",
                reason=boundary.reason,
                consent_state=boundary.consent_state,
                bytes_written=0,
                latency_ms=_elapsed_ms(t0),
            )

        ok, verify_reason, report = validate_proof_carrying_capsule(
            capsule,
            forbidden_usernames=forbidden_usernames,
            forbidden_slugs=forbidden_slugs,
        )
        if not ok:
            violations = report.violations if report.violations else (verify_reason,)
            reason = (
                "privacy_or_integrity_violation"
                if verify_reason == "privacy_violation"
                else verify_reason
            )
            return FederationTransferReceipt(
                status="REJECTED",
                reason=reason,
                capsule_id=(
                    str(capsule.get("capsule_id"))
                    if isinstance(capsule, Mapping) and isinstance(capsule.get("capsule_id"), str)
                    else None
                ),
                merkle_leaf_hash=report.merkle_leaf_hash or None,
                consent_state=boundary.consent_state,
                bytes_written=0,
                violations=violations,
                latency_ms=_elapsed_ms(t0),
            )

        return _persist_verified_capsule(
            repo_root,
            capsule,
            boundary=boundary,
            federation_dir=federation_dir,
            payload_sha256=report.payload_sha256,
            record_ledger=record_ledger,
            t0=t0,
        )

    def _import_with_validator(
        self,
        repo_root: str | Path,
        *,
        federation_dir: str | Path | None,
        global_consent_path: str | Path | None,
        source_peer_repo: str | Path | None,
        kind: str | None,
        proof_carrying_only: bool,
        forbidden_usernames: Sequence[str] = (),
        forbidden_slugs: Sequence[str] = (),
        record_ledger: bool,
    ) -> FederationImportResult:
        t0 = time.perf_counter()

        # 1-4. Consent, airgap override, and peer allowlist BEFORE any federation_dir touch.
        record = load_consent_record(repo_root, global_consent_path=global_consent_path)
        boundary = self.check_consent_boundary(
            repo_root,
            global_consent_path=global_consent_path,
            peer_repo=source_peer_repo,
        )
        if not boundary.allowed:
            return FederationImportResult(
                status="BLOCKED",
                reason=boundary.reason,
                consent_state=boundary.consent_state,
                capsules=(),
                rejected=(),
                bytes_read=0,
                latency_ms=_elapsed_ms(t0),
            )

        enforce_producer_allowlist = (
            isinstance(record, ConsentRecord) and record.scope == "selected_peer_repos"
        )
        allowed_peer_repos = (
            _safe_allowed_peer_refs(record.allowed_peer_repos)
            if enforce_producer_allowlist
            else set()
        )

        fed_dir = _resolve_federation_dir(federation_dir)
        capsules_dir = fed_dir / "capsules"
        admitted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        bytes_read = 0

        if not capsules_dir.is_dir():
            result_reason = "no_capsules"
        else:
            result_reason = "ok"
            for path in sorted(capsules_dir.glob("*.json")):
                if not path.is_file():
                    continue
                raw_bytes = path.read_bytes()
                bytes_read += len(raw_bytes)
                try:
                    data = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    rejected.append(
                        {
                            "file": path.name,
                            "capsule_id": None,
                            "reason": "invalid_json",
                            "violations": ["invalid_json"],
                        }
                    )
                    continue

                if not isinstance(data, Mapping):
                    rejected.append(
                        {
                            "file": path.name,
                            "capsule_id": None,
                            "reason": "invalid_capsule_type",
                            "violations": ["invalid_capsule_type"],
                        }
                    )
                    continue

                if proof_carrying_only:
                    ok, verify_reason, report = validate_proof_carrying_capsule(
                        data,
                        forbidden_usernames=forbidden_usernames,
                        forbidden_slugs=forbidden_slugs,
                    )
                else:
                    ok, verify_reason, report = verify_federation_capsule(data)

                if not ok:
                    violations = list(report.violations) if report.violations else [verify_reason]
                    raw_cid = data.get("capsule_id")
                    rejected.append(
                        {
                            "file": path.name,
                            "capsule_id": raw_cid if isinstance(raw_cid, str) else None,
                            "reason": verify_reason,
                            "violations": violations,
                        }
                    )
                    continue

                if enforce_producer_allowlist:
                    producer_canon = canonicalize_repo_ref(data.get("producer_repo_slug"))
                    if not producer_canon or producer_canon not in allowed_peer_repos:
                        raw_cid = data.get("capsule_id")
                        rejected.append(
                            {
                                "file": path.name,
                                "capsule_id": raw_cid if isinstance(raw_cid, str) else None,
                                "reason": "producer_not_allowlisted",
                                "violations": ["producer_not_allowlisted"],
                            }
                        )
                        continue

                if not proof_carrying_only and kind is not None and data.get("kind") != kind:
                    continue

                admitted.append(dict(data))

        if record_ledger:
            kind_filter = (
                "proof_carrying_capsule"
                if proof_carrying_only
                else (kind if kind is not None else "all")
            )
            _record_ledger_pair(
                repo_root,
                capability_id=FEDERATION_CAPABILITY_IMPORT,
                provenance={
                    "admitted_count": len(admitted),
                    "rejected_count": len(rejected),
                    "bytes_read": bytes_read,
                    "kind_filter": kind_filter,
                    "consent_state": boundary.consent_state,
                    "scope": boundary.scope,
                },
            )

        return FederationImportResult(
            status="OK",
            reason=result_reason,
            consent_state=boundary.consent_state,
            capsules=tuple(admitted),
            rejected=tuple(rejected),
            bytes_read=bytes_read,
            latency_ms=_elapsed_ms(t0),
        )

    def import_capsules(
        self,
        repo_root: str | Path,
        *,
        federation_dir: str | Path | None = None,
        global_consent_path: str | Path | None = None,
        source_peer_repo: str | Path | None = None,
        kind: str | None = None,
        record_ledger: bool = True,
    ) -> FederationImportResult:
        """Enforce consent and peer allowlist, then read and re-verify capsules."""
        return self._import_with_validator(
            repo_root,
            federation_dir=federation_dir,
            global_consent_path=global_consent_path,
            source_peer_repo=source_peer_repo,
            kind=kind,
            proof_carrying_only=False,
            record_ledger=record_ledger,
        )

    def import_proof_carrying_capsules(
        self,
        repo_root: str | Path,
        *,
        federation_dir: str | Path | None = None,
        global_consent_path: str | Path | None = None,
        source_peer_repo: str | Path | None = None,
        forbidden_usernames: Sequence[str] = (),
        forbidden_slugs: Sequence[str] = (),
        record_ledger: bool = True,
    ) -> FederationImportResult:
        """Enforce consent boundary, then read and validate ProofCarryingCapsules only."""
        return self._import_with_validator(
            repo_root,
            federation_dir=federation_dir,
            global_consent_path=global_consent_path,
            source_peer_repo=source_peer_repo,
            kind="proof_carrying_capsule",
            proof_carrying_only=True,
            forbidden_usernames=forbidden_usernames,
            forbidden_slugs=forbidden_slugs,
            record_ledger=record_ledger,
        )
