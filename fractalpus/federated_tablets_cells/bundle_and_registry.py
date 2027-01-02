"""Bundle model, publisher keyring, and zero-trust local registry for federated tablets."""
from __future__ import annotations

import copy
import hashlib
import hmac
import importlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _REQUIRED_BUNDLE_KEYS,
    SCHEMA_VERSION,
    HygieneViolationError,
    _validate_bundle_fields,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    IntegrityError,
    _parse_iso_utc,
    _signature_message_bytes,
    _utc_now_iso,
    _validate_signature_shape,
    canonical_json_bytes,
    compute_bundle_id,
)


@dataclass
class VerificationResult:
    """Outcome returned by a local verifier callback."""

    passed: bool
    witness: dict[str, Any]
    duration_ms: float = 0.0


@dataclass
class BundleRecord:
    """Registry entry tracking trust tier, admission timestamp, and witness."""

    bundle: FederatedBundle
    trust_tier: str
    admitted_utc: str
    verification_witness: dict[str, Any]
    superseded_by: str | None = None


@dataclass
class SyncReport:
    """Structured summary of a directory sync run."""

    admitted: list[str] = field(default_factory=list)
    rejected_local_check: list[str] = field(default_factory=list)
    rejected_hygiene: list[dict[str, Any]] = field(default_factory=list)
    rejected_integrity: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)


@dataclass
class PruneReport:
    """Summary returned by ``FederatedRegistry.prune``."""

    expired_ids: list[str]
    superseded_ids: list[str]
    active_remaining: int


@dataclass
class FederatedBundle:
    """Content-addressed federated artifact envelope."""

    schema_version: str
    artifact_type: str
    publisher_id: str
    created_utc: str
    reason: str
    expiry_utc: str
    scope_tags: tuple[str, ...]
    payload: dict[str, Any]
    supersedes_bundle_id: str | None = None
    remote_claims: dict[str, Any] = field(default_factory=dict)
    bundle_id: str = ""
    signature: dict[str, Any] | None = None

    def unsigned_body(self) -> dict[str, Any]:
        """Return a deep-copied unsigned body dict excluding bundle_id and signature."""
        return {
            "schema_version": self.schema_version,
            "artifact_type": self.artifact_type,
            "publisher_id": self.publisher_id,
            "created_utc": self.created_utc,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "scope_tags": list(self.scope_tags),
            "payload": copy.deepcopy(self.payload),
            "supersedes_bundle_id": self.supersedes_bundle_id,
            "remote_claims": copy.deepcopy(self.remote_claims),
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full bundle including bundle_id and signature."""
        data = self.unsigned_body()
        data["bundle_id"] = self.bundle_id
        data["signature"] = copy.deepcopy(self.signature) if self.signature is not None else None
        return data

    def to_canonical_json(self) -> str:
        """Serialize the full bundle as canonical UTF-8 JSON text."""
        return canonical_json_bytes(self.to_dict()).decode("utf-8")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FederatedBundle:
        """Strictly parse and validate a bundle mapping."""
        if not isinstance(data, Mapping):
            raise IntegrityError("Bundle data must be a mapping")
        missing = sorted(k for k in _REQUIRED_BUNDLE_KEYS if k not in data)
        if missing:
            raise IntegrityError(f"Missing required bundle keys: {', '.join(missing)}")

        normalized, bundle_id, sig = _validate_bundle_fields(
            schema_version=data.get("schema_version"),
            artifact_type=data.get("artifact_type"),
            publisher_id=data.get("publisher_id"),
            created_utc=data.get("created_utc"),
            reason=data.get("reason"),
            expiry_utc=data.get("expiry_utc"),
            scope_tags=data.get("scope_tags"),
            payload=data.get("payload"),
            supersedes_bundle_id=data.get("supersedes_bundle_id"),
            remote_claims=data.get("remote_claims", {}),
            bundle_id=data.get("bundle_id"),
            signature=data.get("signature"),
            require_bundle_id=True,
        )
        return cls(
            schema_version=normalized["schema_version"],
            artifact_type=normalized["artifact_type"],
            publisher_id=normalized["publisher_id"],
            created_utc=normalized["created_utc"],
            reason=normalized["reason"],
            expiry_utc=normalized["expiry_utc"],
            scope_tags=tuple(normalized["scope_tags"]),
            payload=normalized["payload"],
            supersedes_bundle_id=normalized["supersedes_bundle_id"],
            remote_claims=normalized["remote_claims"],
            bundle_id=bundle_id,
            signature=sig,
        )

    @classmethod
    def create(
        cls,
        *,
        artifact_type: str,
        publisher_id: str,
        reason: str,
        expiry_utc: str,
        payload: Mapping[str, Any],
        scope_tags: Sequence[str] = (),
        created_utc: str | None = None,
        supersedes_bundle_id: str | None = None,
        remote_claims: Mapping[str, Any] | None = None,
        schema_version: str = SCHEMA_VERSION,
    ) -> FederatedBundle:
        """Create and content-address a new validated ``FederatedBundle``."""
        ts = _utc_now_iso() if created_utc is None else created_utc
        normalized, _, _ = _validate_bundle_fields(
            schema_version=schema_version,
            artifact_type=artifact_type,
            publisher_id=publisher_id,
            created_utc=ts,
            reason=reason,
            expiry_utc=expiry_utc,
            scope_tags=list(scope_tags),
            payload=payload,
            supersedes_bundle_id=supersedes_bundle_id,
            remote_claims=remote_claims if remote_claims is not None else {},
            require_bundle_id=False,
        )
        bundle_id = compute_bundle_id(normalized)
        return cls(
            schema_version=normalized["schema_version"],
            artifact_type=normalized["artifact_type"],
            publisher_id=normalized["publisher_id"],
            created_utc=normalized["created_utc"],
            reason=normalized["reason"],
            expiry_utc=normalized["expiry_utc"],
            scope_tags=tuple(normalized["scope_tags"]),
            payload=normalized["payload"],
            supersedes_bundle_id=normalized["supersedes_bundle_id"],
            remote_claims=normalized["remote_claims"],
            bundle_id=bundle_id,
            signature=None,
        )


class PublisherKeyring:
    """HMAC-SHA256 keyring for detached bundle signing and verification."""

    def __init__(self, keys: Mapping[str, bytes] | None = None) -> None:
        self._keys: dict[str, bytes] = {}
        if keys is not None:
            for key_id, secret in keys.items():
                self.add_key(key_id, secret)

    def add_key(self, key_id: str, secret: bytes) -> None:
        """Register a publisher signing key."""
        if not isinstance(key_id, str) or not key_id.strip():
            raise IntegrityError("key_id must be a non-empty string")
        if not isinstance(secret, (bytes, bytearray)) or len(secret) == 0:
            raise IntegrityError("secret must be non-empty bytes")
        self._keys[key_id] = bytes(secret)

    def sign_bundle(self, bundle: FederatedBundle, key_id: str) -> FederatedBundle:
        """Return a new bundle signed with the specified keyring key."""
        if not isinstance(bundle, FederatedBundle):
            raise IntegrityError("bundle must be a FederatedBundle")
        if key_id not in self._keys:
            raise IntegrityError(f"Unknown signing key_id: {key_id!r}")
        verify_bundle_integrity(bundle, keyring=None, require_signature=False)
        digest = hmac.new(
            self._keys[key_id],
            _signature_message_bytes(bundle),
            hashlib.sha256,
        ).hexdigest()
        return FederatedBundle(
            schema_version=bundle.schema_version,
            artifact_type=bundle.artifact_type,
            publisher_id=bundle.publisher_id,
            created_utc=bundle.created_utc,
            reason=bundle.reason,
            expiry_utc=bundle.expiry_utc,
            scope_tags=tuple(bundle.scope_tags),
            payload=copy.deepcopy(bundle.payload),
            supersedes_bundle_id=bundle.supersedes_bundle_id,
            remote_claims=copy.deepcopy(bundle.remote_claims),
            bundle_id=bundle.bundle_id,
            signature={"algorithm": "hmac-sha256", "key_id": key_id, "digest": digest},
        )

    def verify_signature(self, bundle: FederatedBundle) -> bool:
        """Verify ``bundle.signature`` in constant time; return False on any mismatch."""
        if not isinstance(bundle, FederatedBundle) or bundle.signature is None:
            return False
        try:
            sig = _validate_signature_shape(bundle.signature)
        except IntegrityError:
            return False
        secret = self._keys.get(sig["key_id"])
        if secret is None:
            return False
        try:
            message = _signature_message_bytes(bundle)
        except IntegrityError:
            return False
        expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig["digest"])


def _load_source_data(
    source: FederatedBundle | Mapping[str, Any] | str | bytes | Path,
) -> tuple[dict[str, Any], FederatedBundle | None]:
    if isinstance(source, FederatedBundle):
        return source.to_dict(), source
    if isinstance(source, Mapping):
        return dict(source), None
    if isinstance(source, Path):
        if source.is_symlink():
            raise IntegrityError("Refusing to import symlink bundle file")
        try:
            raw_text = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise IntegrityError(f"Failed to read bundle file: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise IntegrityError(f"Malformed JSON in bundle file: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IntegrityError("Bundle JSON root must be an object")
        return parsed, None
    if isinstance(source, (bytes, bytearray)):
        try:
            raw_text = bytes(source).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(f"Invalid UTF-8 bundle bytes: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise IntegrityError(f"Malformed JSON in bundle bytes: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IntegrityError("Bundle JSON root must be an object")
        return parsed, None
    if isinstance(source, str):
        try:
            parsed = json.loads(source)
        except json.JSONDecodeError as exc:
            raise IntegrityError(f"Malformed JSON in bundle string: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IntegrityError("Bundle JSON root must be an object")
        return parsed, None
    raise IntegrityError(f"Unsupported bundle source type: {type(source).__name__}")


def _get_facade() -> Any:
    mod = sys.modules.get("fractalpus.federated_tablets")
    if mod is not None:
        return mod
    try:
        return importlib.import_module("fractalpus.federated_tablets")
    except ImportError:
        return None


def _run_verifier(
    verifier: Callable[[FederatedBundle], VerificationResult],
    bundle: FederatedBundle,
) -> tuple[str, dict[str, Any]]:
    started = time.perf_counter()
    try:
        result = verifier(bundle)
    except Exception as exc:  # fail-closed on verifier exceptions
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return (
            "rejected_local_check",
            {
                "error": f"verifier_exception:{type(exc).__name__}",
                "detail": str(exc)[:256],
                "duration_ms": elapsed_ms,
                "passed": False,
            },
        )
    elapsed_ms = result.duration_ms if result.duration_ms else (time.perf_counter() - started) * 1000.0
    witness = copy.deepcopy(result.witness) if isinstance(result.witness, dict) else {"raw": str(result.witness)}
    witness["duration_ms"] = elapsed_ms
    witness["passed"] = bool(result.passed)
    tier = "locally_verified" if result.passed else "rejected_local_check"
    return tier, witness


class FederatedRegistry:
    """Zero-trust local admissions registry for federated artifacts."""

    def __init__(
        self,
        *,
        tablet_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        scar_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        keyring: PublisherKeyring | None = None,
        require_signature: bool = False,
        forbidden_patterns: Sequence[str] = (),
    ) -> None:
        self.tablet_verifier = tablet_verifier
        self.scar_verifier = scar_verifier
        self.keyring = keyring
        self.require_signature = require_signature
        self.forbidden_patterns: tuple[str, ...] = tuple(forbidden_patterns)
        self._records: dict[str, BundleRecord] = {}

    def _check_supersession_cycle(self, new_id: str, target_id: str) -> None:
        if target_id == new_id:
            raise IntegrityError("supersession_cycle_detected")
        visited: set[str] = {new_id}
        current: str | None = target_id
        while current is not None:
            if current in visited:
                raise IntegrityError("supersession_cycle_detected")
            visited.add(current)
            rec = self._records.get(current)
            if rec is None:
                break
            current = rec.bundle.supersedes_bundle_id

    def import_bundle(
        self,
        source: FederatedBundle | Mapping[str, Any] | str | bytes | Path,
        *,
        now_utc: str | None = None,
        tablet_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
        scar_verifier: Callable[[FederatedBundle], VerificationResult] | None = None,
    ) -> BundleRecord:
        """Scan, verify, deduplicate, check expiry/supersession, and admit a bundle."""
        raw_data, _ = _load_source_data(source)

        violations = scan_bundle_hygiene(raw_data, forbidden_patterns=self.forbidden_patterns)
        if violations:
            raise HygieneViolationError(violations)

        bundle = FederatedBundle.from_dict(raw_data)
        verify_bundle_integrity(
            bundle,
            keyring=self.keyring,
            require_signature=self.require_signature,
        )

        # Deduplication
        existing = self._records.get(bundle.bundle_id)
        if existing is not None:
            if canonical_json_bytes(existing.bundle.unsigned_body()) != canonical_json_bytes(bundle.unsigned_body()):
                raise IntegrityError("bundle_id collision with differing canonical unsigned body")
            return existing

        effective_now_iso = _utc_now_iso() if now_utc is None else now_utc
        now_dt = _parse_iso_utc(effective_now_iso, "now_utc")
        expiry_dt = _parse_iso_utc(bundle.expiry_utc, "expiry_utc")

        if expiry_dt <= now_dt:
            record = BundleRecord(
                bundle=bundle,
                trust_tier="expired",
                admitted_utc=effective_now_iso,
                verification_witness={"expired": True, "expiry_utc": bundle.expiry_utc},
            )
            self._records[bundle.bundle_id] = record
            return record

        if bundle.artifact_type == "knowledge_tablet":
            verifier = tablet_verifier if tablet_verifier is not None else self.tablet_verifier
            if verifier is None:
                tier = "rejected_local_check"
                witness: dict[str, Any] = {"error": "local_verifier_required", "passed": False}
            else:
                facade = _get_facade()
                runner = getattr(facade, "_run_verifier", _run_verifier) if facade is not None else _run_verifier
                tier, witness = runner(verifier, bundle)
        elif bundle.artifact_type == "graveyard_scar":
            verifier = scar_verifier if scar_verifier is not None else self.scar_verifier
            if verifier is None:
                tier = "locally_verified"
                witness = {"passed": True, "failing_witness_present": True}
            else:
                facade = _get_facade()
                runner = getattr(facade, "_run_verifier", _run_verifier) if facade is not None else _run_verifier
                tier, witness = runner(verifier, bundle)
        else:  # eval_receipt
            tier = "locally_verified"
            witness = {
                "passed": True,
                "outcome": bundle.payload["outcome"],
                "manifest_sha256": bundle.payload["manifest_sha256"],
            }

        # Check supersession cycle BEFORE mutating registry state.
        if tier == "locally_verified" and bundle.supersedes_bundle_id is not None:
            self._check_supersession_cycle(bundle.bundle_id, bundle.supersedes_bundle_id)

        record = BundleRecord(
            bundle=bundle,
            trust_tier=tier,
            admitted_utc=effective_now_iso,
            verification_witness=witness,
        )
        self._records[bundle.bundle_id] = record

        if tier == "locally_verified":
            # Forward direction: supersede an already-present target.
            if bundle.supersedes_bundle_id is not None:
                target = self._records.get(bundle.supersedes_bundle_id)
                if target is not None and target.trust_tier == "locally_verified":
                    target.trust_tier = "superseded"
                    target.superseded_by = bundle.bundle_id
            # Reverse direction: an already-present locally_verified record may supersede this arrival.
            for bid in sorted(self._records):
                if bid == bundle.bundle_id:
                    continue
                other = self._records[bid]
                if (
                    other.trust_tier == "locally_verified"
                    and other.bundle.supersedes_bundle_id == bundle.bundle_id
                ):
                    record.trust_tier = "superseded"
                    record.superseded_by = other.bundle.bundle_id
                    break

        return record

    def prune(self, *, now_utc: str | None = None) -> PruneReport:
        """Mark expired active records and return cumulative sorted inventory.

        ``expired_ids`` and ``superseded_ids`` report the cumulative sorted
        inventory of expired and superseded records in the registry alongside
        ``active_remaining``.
        """
        effective_now_iso = _utc_now_iso() if now_utc is None else now_utc
        now_dt = _parse_iso_utc(effective_now_iso, "now_utc")
        expired_ids: list[str] = []
        superseded_ids: list[str] = []
        active_remaining = 0

        for bundle_id, rec in self._records.items():
            if rec.trust_tier == "locally_verified":
                expiry_dt = _parse_iso_utc(rec.bundle.expiry_utc, "expiry_utc")
                if expiry_dt <= now_dt:
                    rec.trust_tier = "expired"
                    expired_ids.append(bundle_id)
                else:
                    active_remaining += 1
            elif rec.trust_tier == "expired":
                expired_ids.append(bundle_id)
            elif rec.trust_tier == "superseded":
                superseded_ids.append(bundle_id)

        return PruneReport(
            expired_ids=sorted(expired_ids),
            superseded_ids=sorted(superseded_ids),
            active_remaining=active_remaining,
        )

    def active_bundles(
        self,
        *,
        artifact_type: str | None = None,
        domain_tag: str | None = None,
        now_utc: str | None = None,
    ) -> list[BundleRecord]:
        """Return sorted active (``locally_verified``) records matching optional filters."""
        effective_now = _utc_now_iso() if now_utc is None else now_utc
        now_dt = _parse_iso_utc(effective_now, "now_utc")
        results: list[BundleRecord] = []
        for bundle_id in sorted(self._records):
            rec = self._records[bundle_id]
            if rec.trust_tier != "locally_verified":
                continue
            if _parse_iso_utc(rec.bundle.expiry_utc, "expiry_utc") <= now_dt:
                continue
            if artifact_type is not None and rec.bundle.artifact_type != artifact_type:
                continue
            if domain_tag is not None:
                tags = rec.bundle.payload.get("domain_tags")
                if not isinstance(tags, list) or domain_tag not in tags:
                    continue
            results.append(rec)
        return results

    def get_record(self, bundle_id: str) -> BundleRecord | None:
        """Return the registry record for ``bundle_id``, or ``None`` if absent."""
        return self._records.get(bundle_id)

    def sync_from_directory(
        self,
        directory: Path | str,
        *,
        now_utc: str | None = None,
    ) -> SyncReport:
        """Deterministically import all ``.json`` and ``.jsonl`` bundles under ``directory``."""
        root_input = Path(directory)
        if root_input.is_symlink():
            raise IntegrityError("Sync directory must not be a symlink")
        if not root_input.exists() or not root_input.is_dir():
            raise IntegrityError(f"Sync directory does not exist or is not a directory: {root_input}")
        root_resolved = root_input.resolve()

        effective_now_iso = _utc_now_iso() if now_utc is None else now_utc
        _parse_iso_utc(effective_now_iso, "now_utc")

        report = SyncReport()
        superseded_seen: set[str] = set()

        def _process_one(source_label: str, item: Any) -> None:
            pre_superseded = {
                bid for bid, rec in self._records.items() if rec.trust_tier == "superseded"
            }
            pre_ids = set(self._records.keys())
            try:
                rec = self.import_bundle(item, now_utc=effective_now_iso)
            except HygieneViolationError as exc:
                report.rejected_hygiene.append({
                    "source": source_label,
                    "codes": [v.code for v in exc.violations],
                    "field_paths": [v.field_path for v in exc.violations],
                })
                return
            except IntegrityError as exc:
                report.rejected_integrity.append({
                    "source": source_label,
                    "error": str(exc),
                })
                return

            if rec.bundle.bundle_id in pre_ids:
                report.duplicates.append(rec.bundle.bundle_id)
                return

            if rec.trust_tier == "locally_verified":
                report.admitted.append(rec.bundle.bundle_id)
            elif rec.trust_tier == "rejected_local_check":
                report.rejected_local_check.append(rec.bundle.bundle_id)
            elif rec.trust_tier == "expired":
                report.expired.append(rec.bundle.bundle_id)

            post_superseded = {
                bid for bid, r in self._records.items() if r.trust_tier == "superseded"
            }
            for newly_sup in sorted(post_superseded - pre_superseded):
                if newly_sup not in superseded_seen:
                    superseded_seen.add(newly_sup)
                    report.superseded.append(newly_sup)

        for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            # Reject symlinked subdirectories without traversing them.
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                dpath = Path(dirpath) / dname
                if dpath.is_symlink():
                    report.rejected_integrity.append({
                        "source": str(dpath),
                        "error": "symlink_directory_rejected",
                    })
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    report.rejected_integrity.append({
                        "source": str(fpath),
                        "error": "symlink_file_rejected",
                    })
                    continue
                try:
                    resolved = fpath.resolve()
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    report.rejected_integrity.append({
                        "source": str(fpath),
                        "error": "path_traversal_rejected",
                    })
                    continue

                suffix = fpath.suffix.lower()
                if suffix == ".json":
                    _process_one(str(fpath), fpath)
                elif suffix == ".jsonl":
                    try:
                        lines = fpath.read_text(encoding="utf-8").splitlines()
                    except (OSError, UnicodeDecodeError) as exc:
                        report.rejected_integrity.append({
                            "source": str(fpath),
                            "error": f"failed_to_read_jsonl:{exc}",
                        })
                        continue
                    for line_no, line in enumerate(lines, start=1):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        _process_one(f"{fpath}:{line_no}", stripped)

        return report
