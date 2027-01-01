"""Signed Executable ``GeniusCapsuleV1`` Federated Packager (Rev 71 Branch 6).

Packages four verified components into a content-addressed, hygiene-attested,
Merkle-rooted, HMAC-SHA256-signed capsule:
1. Slim C5 Arrival Tablet (strict ``<= 32768`` canonical UTF-8 JSON bytes).
2. Executable ``smartscript.v2`` Portal validated via ``fractalpus.smartscripts.dag``.
3. ``SquadCartridge`` specialist role parameters.
4. Deterministic verifier command/hash contract.

Pure Python 3.10+ stdlib + internal Fractalpus imports. ``python -I`` safe,
zero external dependencies, zero network calls.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.capsules.airlock import (
    CapsuleAirlockError,
    audit_capsule_airlock,
    redact_capsule_payload,
)
from fractalpus.federation_consent.consent_store import (
    CONSENT_STATES,
    ConsentRecord,
    canonicalize_repo_ref,
    load_consent_record,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagPlan,
    DagValidationError,
)
from fractalpus.tablets_federated.scrubber import (
    scan_tablet_hygiene,
    scrub_tablet_payload,
)

GENIUS_CAPSULE_SCHEMA_VERSION = "genius_capsule.v1"
MAX_ARRIVAL_TABLET_BYTES = 32_768
VALID_SCOPES: frozenset[str] = frozenset({"intra_repo", "cross_project"})
SIGNATURE_ALGORITHM = "hmac-sha256"
SECTION_NAMES: tuple[str, ...] = (
    "arrival_tablet",
    "portal",
    "squad_cartridge",
    "verifier_spec",
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_PREFIX_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

__all__ = [
    "GENIUS_CAPSULE_SCHEMA_VERSION",
    "MAX_ARRIVAL_TABLET_BYTES",
    "SECTION_NAMES",
    "SIGNATURE_ALGORITHM",
    "VALID_SCOPES",
    "ArrivalTabletBudgetError",
    "CapsuleExportReceipt",
    "CapsuleHygieneError",
    "CapsuleInspectSummary",
    "CapsuleValidationError",
    "CapsuleVerificationResult",
    "FederationConsentBlockedError",
    "GeniusCapsuleError",
    "GeniusCapsuleV1",
    "canonical_json_bytes",
    "check_federation_consent",
    "compute_merkle_root",
    "export_genius_capsule",
    "inspect_capsule",
    "load_genius_capsule",
    "pack_genius_capsule",
    "save_genius_capsule",
    "sign_capsule",
    "verify_capsule",
]


class GeniusCapsuleError(ValueError):
    """Base exception for GeniusCapsuleV1 packaging, signing, and verification."""


class ArrivalTabletBudgetError(GeniusCapsuleError):
    """Raised when an Arrival Tablet exceeds the strict 32768-byte budget."""


class CapsuleHygieneError(GeniusCapsuleError):
    """Raised when capsule content fails zero-leakage hygiene checks."""


class FederationConsentBlockedError(GeniusCapsuleError):
    """Raised when cross-project export is blocked by federation consent state."""


class CapsuleValidationError(GeniusCapsuleError):
    """Raised when capsule schema or component validation fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize *obj* to deterministic canonical UTF-8 JSON bytes."""
    try:
        text = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CapsuleValidationError(f"Value is not canonical JSON serializable: {exc}") from exc
    return text.encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_valid_sha256_spec(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(_HEX64_RE.match(value) or _SHA256_PREFIX_RE.match(value))


def compute_merkle_root(section_hashes: Mapping[str, str]) -> str:
    """Compute a deterministic SHA-256 Merkle root over sorted section hashes."""
    if not section_hashes:
        raise CapsuleValidationError("section_hashes must be non-empty")
    level: list[bytes] = []
    for key in sorted(section_hashes.keys()):
        digest = section_hashes[key]
        if not isinstance(digest, str) or not _HEX64_RE.match(digest):
            raise CapsuleValidationError(f"Invalid SHA-256 hex digest for section {key!r}")
        leaf = hashlib.sha256(f"leaf:{key}:{digest}".encode()).digest()
        level.append(leaf)
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        next_level: list[bytes] = []
        for idx in range(0, len(level), 2):
            combined = hashlib.sha256(b"node:" + level[idx] + level[idx + 1]).digest()
            next_level.append(combined)
        level = next_level
    return level[0].hex()


def _validate_arrival_tablet(arrival_tablet: Any) -> int:
    if not isinstance(arrival_tablet, Mapping) or not arrival_tablet:
        raise CapsuleValidationError("arrival_tablet must be a non-empty JSON object")
    raw_bytes = canonical_json_bytes(dict(arrival_tablet))
    byte_len = len(raw_bytes)
    if byte_len > MAX_ARRIVAL_TABLET_BYTES:
        raise ArrivalTabletBudgetError(
            f"arrival_tablet canonical size {byte_len} bytes exceeds limit "
            f"({MAX_ARRIVAL_TABLET_BYTES} bytes)"
        )
    return byte_len


def _validate_portal(portal: Any) -> tuple[DagPlan, str]:
    if not isinstance(portal, Mapping):
        raise CapsuleValidationError("portal must be a JSON object")
    schema_version = portal.get("schema_version")
    if schema_version != PLAN_SCHEMA_VERSION:
        raise CapsuleValidationError(
            f"portal schema_version must be {PLAN_SCHEMA_VERSION!r}, got {schema_version!r}"
        )
    try:
        plan = DagPlan.from_dict(portal)
    except (DagValidationError, KeyError, TypeError, ValueError) as exc:
        raise CapsuleValidationError(f"Invalid smartscript.v2 portal: {exc}") from exc
    portal_sha256 = _sha256_hex(canonical_json_bytes(dict(portal)))
    return plan, portal_sha256


def _validate_squad_cartridge(squad_cartridge: Any) -> None:
    if not isinstance(squad_cartridge, Mapping) or not squad_cartridge:
        raise CapsuleValidationError("squad_cartridge must be a non-empty JSON object")
    canonical_json_bytes(dict(squad_cartridge))
    squad_id = squad_cartridge.get("squad_id") or squad_cartridge.get("name")
    if not isinstance(squad_id, str) or not squad_id.strip():
        raise CapsuleValidationError(
            "squad_cartridge must include a non-empty 'squad_id' or 'name' string"
        )
    has_payload = False
    for key in ("roles", "cartridges", "slots", "parameters"):
        val = squad_cartridge.get(key)
        if isinstance(val, (Mapping, Sequence)) and not isinstance(val, (str, bytes)) and len(val) > 0:
            has_payload = True
            break
    if not has_payload:
        raise CapsuleValidationError(
            "squad_cartridge must define non-empty 'roles', 'cartridges', 'slots', or 'parameters'"
        )


def _validate_verifier_spec(verifier_spec: Any) -> None:
    if not isinstance(verifier_spec, Mapping) or not verifier_spec:
        raise CapsuleValidationError("verifier_spec must be a non-empty JSON object")
    canonical_json_bytes(dict(verifier_spec))
    verifier_id = verifier_spec.get("verifier_id")
    if not isinstance(verifier_id, str) or not verifier_id.strip():
        raise CapsuleValidationError("verifier_spec.verifier_id must be a non-empty string")
    command = verifier_spec.get("command")
    if isinstance(command, str):
        if not command.strip():
            raise CapsuleValidationError("verifier_spec.command string must be non-empty")
    elif isinstance(command, Sequence) and not isinstance(command, (bytes, bytearray)):
        if len(command) == 0 or not all(isinstance(arg, str) and arg.strip() for arg in command):
            raise CapsuleValidationError(
                "verifier_spec.command list must contain non-empty strings"
            )
    else:
        raise CapsuleValidationError(
            "verifier_spec.command must be a non-empty string or list of strings"
        )
    expected_exit = verifier_spec.get("expected_exit_code", 0)
    if isinstance(expected_exit, bool) or not isinstance(expected_exit, int):
        raise CapsuleValidationError("verifier_spec.expected_exit_code must be an integer")
    if (
        "expected_sha256" in verifier_spec
        and verifier_spec["expected_sha256"] is not None
        and not _is_valid_sha256_spec(verifier_spec["expected_sha256"])
    ):
        raise CapsuleValidationError(
            "verifier_spec.expected_sha256 must be lowercase 64-char hex or 'sha256:<64-hex>'"
        )
    if "artifact_hashes" in verifier_spec and verifier_spec["artifact_hashes"] is not None:
        hashes = verifier_spec["artifact_hashes"]
        if not isinstance(hashes, Mapping):
            raise CapsuleValidationError("verifier_spec.artifact_hashes must be a JSON object")
        for name, digest in hashes.items():
            if not isinstance(name, str) or not name.strip():
                raise CapsuleValidationError("verifier_spec.artifact_hashes keys must be non-empty strings")
            if not _is_valid_sha256_spec(digest):
                raise CapsuleValidationError(
                    f"verifier_spec.artifact_hashes[{name!r}] must be lowercase 64-char hex or 'sha256:<64-hex>'"
                )


def check_federation_consent(
    scope: str,
    *,
    repo_root: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
    consent_state: str | None = None,
) -> tuple[bool, str, str]:
    """Evaluate federation consent fail-closed.

    Returns ``(allowed, effective_consent_state, reason)``.
    """
    if scope not in VALID_SCOPES:
        raise CapsuleValidationError(f"Invalid scope {scope!r}; expected one of {sorted(VALID_SCOPES)}")

    if scope == "intra_repo":
        effective = consent_state if consent_state in CONSENT_STATES else "intra_repo_local"
        return True, effective, "intra_repo scope is always allowed"

    # cross_project scope: fail closed unless explicitly granted; airgap_override always wins.
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    record: ConsentRecord = load_consent_record(root, global_consent_path=global_consent_path)
    if record.source == "airgap_override":
        return False, record.consent_state, "cross_project export blocked: airgap_override active"

    if consent_state is not None:
        if consent_state not in CONSENT_STATES:
            return False, str(consent_state), f"invalid federation consent_state {consent_state!r}"
        if consent_state == "granted":
            return True, "granted", "cross_project export allowed by explicit granted consent"
        return False, consent_state, f"cross_project export blocked: federation.consent_state={consent_state!r}"

    if not record.enabled or record.consent_state != "granted":
        return (
            False,
            record.consent_state,
            f"cross_project export blocked: federation.consent_state={record.consent_state!r}",
        )
    if record.scope == "selected_peer_repos":
        if peer_repo is None or not str(peer_repo).strip():
            return (
                False,
                record.consent_state,
                "cross_project export blocked: peer_repo required for selected_peer_repos consent",
            )
        canon_peer = canonicalize_repo_ref(peer_repo)
        if canon_peer not in record.allowed_peer_repos:
            return (
                False,
                record.consent_state,
                f"cross_project export blocked: peer_repo {canon_peer!r} is not allowlisted",
            )
    return True, record.consent_state, "cross_project export allowed by granted federation consent"


@dataclass(frozen=True)
class GeniusCapsuleV1:
    """Immutable signed executable GeniusCapsuleV1 artifact."""

    schema_version: str
    capsule_id: str
    title: str
    domain_pack: str
    publisher_id: str
    scope: str
    created_utc: str
    arrival_tablet: dict[str, Any]
    portal: dict[str, Any]
    squad_cartridge: dict[str, Any]
    verifier_spec: dict[str, Any]
    portal_sha256: str
    arrival_tablet_bytes: int
    section_hashes: dict[str, str]
    merkle_root: str
    hygiene_attestation: dict[str, Any]
    signature: dict[str, Any] | None = None

    def _unsigned_manifest_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "title": self.title,
            "domain_pack": self.domain_pack,
            "publisher_id": self.publisher_id,
            "scope": self.scope,
            "created_utc": self.created_utc,
            "arrival_tablet": copy.deepcopy(self.arrival_tablet),
            "portal": copy.deepcopy(self.portal),
            "squad_cartridge": copy.deepcopy(self.squad_cartridge),
            "verifier_spec": copy.deepcopy(self.verifier_spec),
            "portal_sha256": self.portal_sha256,
            "arrival_tablet_bytes": self.arrival_tablet_bytes,
            "section_hashes": dict(self.section_hashes),
            "merkle_root": self.merkle_root,
            "hygiene_attestation": copy.deepcopy(self.hygiene_attestation),
        }

    def signing_payload_bytes(self) -> bytes:
        """Return canonical bytes covered by the HMAC-SHA256 signature."""
        payload = self._unsigned_manifest_dict()
        payload["capsule_id"] = self.capsule_id
        return canonical_json_bytes(payload)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this capsule to a JSON-compatible dict."""
        data = self._unsigned_manifest_dict()
        data["capsule_id"] = self.capsule_id
        data["signature"] = copy.deepcopy(self.signature) if self.signature is not None else None
        return data

    def canonical_bytes(self) -> bytes:
        """Return deterministic canonical UTF-8 JSON bytes for this capsule."""
        return canonical_json_bytes(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GeniusCapsuleV1:
        """Deserialize a ``GeniusCapsuleV1`` from a mapping."""
        if not isinstance(data, Mapping):
            raise CapsuleValidationError("Capsule payload must be a JSON object")
        required = (
            "schema_version",
            "capsule_id",
            "title",
            "domain_pack",
            "publisher_id",
            "scope",
            "created_utc",
            "arrival_tablet",
            "portal",
            "squad_cartridge",
            "verifier_spec",
            "portal_sha256",
            "arrival_tablet_bytes",
            "section_hashes",
            "merkle_root",
            "hygiene_attestation",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise CapsuleValidationError(f"Missing required capsule fields: {missing}")
        sig = data.get("signature")
        if sig is not None and not isinstance(sig, Mapping):
            raise CapsuleValidationError("signature must be a JSON object or null")
        return cls(
            schema_version=str(data["schema_version"]),
            capsule_id=str(data["capsule_id"]),
            title=str(data["title"]),
            domain_pack=str(data["domain_pack"]),
            publisher_id=str(data["publisher_id"]),
            scope=str(data["scope"]),
            created_utc=str(data["created_utc"]),
            arrival_tablet=copy.deepcopy(dict(data["arrival_tablet"]))
            if isinstance(data["arrival_tablet"], Mapping)
            else data["arrival_tablet"],
            portal=copy.deepcopy(dict(data["portal"]))
            if isinstance(data["portal"], Mapping)
            else data["portal"],
            squad_cartridge=copy.deepcopy(dict(data["squad_cartridge"]))
            if isinstance(data["squad_cartridge"], Mapping)
            else data["squad_cartridge"],
            verifier_spec=copy.deepcopy(dict(data["verifier_spec"]))
            if isinstance(data["verifier_spec"], Mapping)
            else data["verifier_spec"],
            portal_sha256=str(data["portal_sha256"]),
            arrival_tablet_bytes=int(data["arrival_tablet_bytes"])
            if not isinstance(data["arrival_tablet_bytes"], bool)
            and isinstance(data["arrival_tablet_bytes"], int)
            else -1,
            section_hashes=dict(data["section_hashes"])
            if isinstance(data["section_hashes"], Mapping)
            else {},
            merkle_root=str(data["merkle_root"]),
            hygiene_attestation=copy.deepcopy(dict(data["hygiene_attestation"]))
            if isinstance(data["hygiene_attestation"], Mapping)
            else {},
            signature=copy.deepcopy(dict(sig)) if isinstance(sig, Mapping) else None,
        )


@dataclass(frozen=True)
class CapsuleVerificationResult:
    """Structured fail-closed verification result."""

    valid: bool
    status: str
    reasons: tuple[str, ...]
    violations: tuple[dict[str, Any], ...]
    capsule_id: str
    merkle_root: str
    arrival_tablet_bytes: int
    signature_valid: bool
    hygiene_clean: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "status": self.status,
            "reasons": list(self.reasons),
            "violations": [dict(v) for v in self.violations],
            "capsule_id": self.capsule_id,
            "merkle_root": self.merkle_root,
            "arrival_tablet_bytes": self.arrival_tablet_bytes,
            "signature_valid": self.signature_valid,
            "hygiene_clean": self.hygiene_clean,
        }


@dataclass(frozen=True)
class CapsuleInspectSummary:
    """Structured summary produced by :func:`inspect_capsule`."""

    capsule_id: str
    schema_version: str
    title: str
    domain_pack: str
    publisher_id: str
    scope: str
    created_utc: str
    arrival_tablet_bytes: int
    arrival_tablet_budget_bytes: int
    portal_summary: dict[str, Any]
    squad_cartridge_summary: dict[str, Any]
    verifier_spec_summary: dict[str, Any]
    merkle_root: str
    section_hashes: dict[str, str]
    signature_summary: dict[str, Any]
    hygiene_attestation: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "capsule_id": self.capsule_id,
            "schema_version": self.schema_version,
            "title": self.title,
            "domain_pack": self.domain_pack,
            "publisher_id": self.publisher_id,
            "scope": self.scope,
            "created_utc": self.created_utc,
            "arrival_tablet_bytes": self.arrival_tablet_bytes,
            "arrival_tablet_budget_bytes": self.arrival_tablet_budget_bytes,
            "portal_summary": copy.deepcopy(self.portal_summary),
            "squad_cartridge_summary": copy.deepcopy(self.squad_cartridge_summary),
            "verifier_spec_summary": copy.deepcopy(self.verifier_spec_summary),
            "merkle_root": self.merkle_root,
            "section_hashes": dict(self.section_hashes),
            "signature_summary": copy.deepcopy(self.signature_summary),
            "hygiene_attestation": copy.deepcopy(self.hygiene_attestation),
        }


@dataclass(frozen=True)
class CapsuleExportReceipt:
    """Receipt returned by :func:`export_genius_capsule`."""

    exported: bool
    status: str
    reason: str
    scope: str
    consent_state: str
    capsule_id: str
    output_path: str | None
    bytes_written: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "exported": self.exported,
            "status": self.status,
            "reason": self.reason,
            "scope": self.scope,
            "consent_state": self.consent_state,
            "capsule_id": self.capsule_id,
            "output_path": self.output_path,
            "bytes_written": self.bytes_written,
        }


def _to_key_bytes(signing_key: bytes | str) -> bytes:
    if isinstance(signing_key, bytes):
        key_bytes = signing_key
    elif isinstance(signing_key, str):
        key_bytes = signing_key.encode("utf-8")
    else:
        raise CapsuleValidationError("signing_key must be bytes or str")
    if not key_bytes:
        raise CapsuleValidationError("signing_key must be non-empty")
    return key_bytes


def sign_capsule(
    capsule: GeniusCapsuleV1,
    signing_key: bytes | str,
    *,
    key_id: str = "default",
) -> GeniusCapsuleV1:
    """Return a copy of *capsule* signed with HMAC-SHA256."""
    kid = str(key_id).strip()
    if not kid:
        raise CapsuleValidationError("key_id must be non-empty")
    key_bytes = _to_key_bytes(signing_key)
    sig_hex = hmac.new(key_bytes, capsule.signing_payload_bytes(), hashlib.sha256).hexdigest().lower()
    signature = {
        "algorithm": SIGNATURE_ALGORITHM,
        "key_id": kid,
        "sig_hex": sig_hex,
    }
    return replace(capsule, signature=signature)


def pack_genius_capsule(
    *,
    arrival_tablet: Mapping[str, Any],
    portal: Mapping[str, Any],
    squad_cartridge: Mapping[str, Any],
    verifier_spec: Mapping[str, Any],
    title: str = "Untitled Genius Capsule",
    domain_pack: str = "general",
    publisher_id: str = "local",
    scope: str = "intra_repo",
    created_utc: str | None = None,
    scrub: bool = True,
    fail_on_unsanitized: bool = False,
    forbidden_patterns: Sequence[str] = (),
    signing_key: bytes | str | None = None,
    key_id: str = "default",
    repo_root: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
    consent_state: str | None = None,
) -> GeniusCapsuleV1:
    """Validate, hygiene-scrub, Merkle-hash, and optionally sign a ``GeniusCapsuleV1``."""
    allowed, _eff_consent, consent_reason = check_federation_consent(
        scope,
        repo_root=repo_root,
        global_consent_path=global_consent_path,
        peer_repo=peer_repo,
        consent_state=consent_state,
    )
    if not allowed:
        raise FederationConsentBlockedError(consent_reason)

    if not isinstance(title, str) or not title.strip():
        raise CapsuleValidationError("title must be a non-empty string")
    if not isinstance(domain_pack, str) or not domain_pack.strip():
        raise CapsuleValidationError("domain_pack must be a non-empty string")
    if not isinstance(publisher_id, str) or not publisher_id.strip():
        raise CapsuleValidationError("publisher_id must be a non-empty string")

    raw_bundle: dict[str, Any] = {
        "title": title.strip(),
        "domain_pack": domain_pack.strip(),
        "publisher_id": publisher_id.strip(),
        "arrival_tablet": copy.deepcopy(dict(arrival_tablet))
        if isinstance(arrival_tablet, Mapping)
        else arrival_tablet,
        "portal": copy.deepcopy(dict(portal)) if isinstance(portal, Mapping) else portal,
        "squad_cartridge": copy.deepcopy(dict(squad_cartridge))
        if isinstance(squad_cartridge, Mapping)
        else squad_cartridge,
        "verifier_spec": copy.deepcopy(dict(verifier_spec))
        if isinstance(verifier_spec, Mapping)
        else verifier_spec,
    }

    # Validate structural types before hygiene scrubbing.
    _validate_arrival_tablet(raw_bundle["arrival_tablet"])
    _validate_portal(raw_bundle["portal"])
    _validate_squad_cartridge(raw_bundle["squad_cartridge"])
    _validate_verifier_spec(raw_bundle["verifier_spec"])

    initial_report = scan_tablet_hygiene(raw_bundle, forbidden_patterns=forbidden_patterns)
    redactions_count = 0
    if not initial_report.clean:
        if fail_on_unsanitized or not scrub:
            codes = sorted({v.code for v in initial_report.violations})
            raise CapsuleHygieneError(
                f"Capsule failed hygiene scan ({len(initial_report.violations)} violations: {codes})"
            )
        scrubbed_bundle, _ = scrub_tablet_payload(
            raw_bundle,
            forbidden_patterns=forbidden_patterns,
            fail_closed=False,
        )
        redactions_count += len(initial_report.violations)
        raw_bundle = scrubbed_bundle

    airlock_report = audit_capsule_airlock(raw_bundle, extra_patterns=forbidden_patterns)
    if not airlock_report.clean:
        if fail_on_unsanitized or not scrub:
            codes = sorted({f.code for f in airlock_report.findings})
            raise CapsuleHygieneError(
                f"Capsule failed airlock audit ({airlock_report.findings_count} findings: {codes})"
            )
        try:
            redacted_bundle, _ = redact_capsule_payload(
                raw_bundle,
                extra_patterns=forbidden_patterns,
            )
        except CapsuleAirlockError as exc:
            raise CapsuleHygieneError(str(exc)) from exc
        redactions_count += airlock_report.findings_count
        raw_bundle = redacted_bundle

    final_report = scan_tablet_hygiene(raw_bundle, forbidden_patterns=forbidden_patterns)
    if not final_report.clean:
        codes = sorted({v.code for v in final_report.violations})
        raise CapsuleHygieneError(
            f"Capsule remained unsanitized after scrubbing ({len(final_report.violations)} violations: {codes})"
        )

    final_airlock_report = audit_capsule_airlock(raw_bundle, extra_patterns=forbidden_patterns)
    if not final_airlock_report.clean:
        codes = sorted({f.code for f in final_airlock_report.findings})
        raise CapsuleHygieneError(
            f"Capsule remained unsanitized after airlock redaction ({final_airlock_report.findings_count} findings: {codes})"
        )

    # Re-validate all 4 sections after scrubbing (e.g. redaction tokens could change byte size).
    clean_tablet = raw_bundle["arrival_tablet"]
    clean_portal = raw_bundle["portal"]
    clean_squad = raw_bundle["squad_cartridge"]
    clean_verifier = raw_bundle["verifier_spec"]

    tablet_bytes = _validate_arrival_tablet(clean_tablet)
    _plan, portal_sha256 = _validate_portal(clean_portal)
    _validate_squad_cartridge(clean_squad)
    _validate_verifier_spec(clean_verifier)

    section_hashes = {
        "arrival_tablet": _sha256_hex(canonical_json_bytes(clean_tablet)),
        "portal": portal_sha256,
        "squad_cartridge": _sha256_hex(canonical_json_bytes(clean_squad)),
        "verifier_spec": _sha256_hex(canonical_json_bytes(clean_verifier)),
    }
    merkle_root = compute_merkle_root(section_hashes)
    hygiene_attestation = {
        "clean": True,
        "redactions_count": redactions_count,
        "attestation_sha256": final_report.digest_sha256,
        "airlock_audit_sha256": final_airlock_report.digest_sha256,
    }

    ts = created_utc if created_utc is not None else _utc_now_iso()
    unsigned_capsule = GeniusCapsuleV1(
        schema_version=GENIUS_CAPSULE_SCHEMA_VERSION,
        capsule_id="",
        title=raw_bundle["title"],
        domain_pack=raw_bundle["domain_pack"],
        publisher_id=raw_bundle["publisher_id"],
        scope=scope,
        created_utc=ts,
        arrival_tablet=clean_tablet,
        portal=clean_portal,
        squad_cartridge=clean_squad,
        verifier_spec=clean_verifier,
        portal_sha256=portal_sha256,
        arrival_tablet_bytes=tablet_bytes,
        section_hashes=section_hashes,
        merkle_root=merkle_root,
        hygiene_attestation=hygiene_attestation,
        signature=None,
    )
    capsule_id = f"sha256:{_sha256_hex(canonical_json_bytes(unsigned_capsule._unsigned_manifest_dict()))}"
    capsule = replace(unsigned_capsule, capsule_id=capsule_id)

    if signing_key is not None:
        capsule = sign_capsule(capsule, signing_key, key_id=key_id)
    return capsule


def verify_capsule(
    capsule: GeniusCapsuleV1 | Mapping[str, Any],
    *,
    signing_key: bytes | str | None = None,
    require_signature: bool = True,
    forbidden_patterns: Sequence[str] = (),
) -> CapsuleVerificationResult:
    """Verify a ``GeniusCapsuleV1`` fail-closed across schema, budget, DAG, hygiene, Merkle, and HMAC."""
    reasons: list[str] = []
    violations: list[dict[str, Any]] = []

    if isinstance(capsule, GeniusCapsuleV1):
        cap = capsule
    elif isinstance(capsule, Mapping):
        try:
            cap = GeniusCapsuleV1.from_dict(capsule)
        except CapsuleValidationError as exc:
            return CapsuleVerificationResult(
                valid=False,
                status="invalid_schema",
                reasons=(str(exc),),
                violations=(),
                capsule_id="",
                merkle_root="",
                arrival_tablet_bytes=0,
                signature_valid=False,
                hygiene_clean=False,
            )
    else:
        return CapsuleVerificationResult(
            valid=False,
            status="invalid_type",
            reasons=("capsule must be a GeniusCapsuleV1 or mapping",),
            violations=(),
            capsule_id="",
            merkle_root="",
            arrival_tablet_bytes=0,
            signature_valid=False,
            hygiene_clean=False,
        )

    if cap.schema_version != GENIUS_CAPSULE_SCHEMA_VERSION:
        reasons.append(
            f"Unsupported schema_version {cap.schema_version!r}; expected {GENIUS_CAPSULE_SCHEMA_VERSION!r}"
        )
    if cap.scope not in VALID_SCOPES:
        reasons.append(f"Invalid scope {cap.scope!r}")

    # 1. Arrival tablet budget check
    actual_tablet_bytes = 0
    try:
        actual_tablet_bytes = _validate_arrival_tablet(cap.arrival_tablet)
        if cap.arrival_tablet_bytes != actual_tablet_bytes:
            reasons.append(
                f"arrival_tablet_bytes mismatch: declared {cap.arrival_tablet_bytes}, actual {actual_tablet_bytes}"
            )
    except ArrivalTabletBudgetError as exc:
        if isinstance(cap.arrival_tablet, Mapping):
            try:
                actual_tablet_bytes = len(canonical_json_bytes(dict(cap.arrival_tablet)))
            except CapsuleValidationError:
                actual_tablet_bytes = 0
        reasons.append(str(exc))
    except CapsuleValidationError as exc:
        reasons.append(str(exc))

    # 2. Portal validation
    actual_portal_sha256 = ""
    try:
        _plan, actual_portal_sha256 = _validate_portal(cap.portal)
        if cap.portal_sha256 != actual_portal_sha256:
            reasons.append("portal_sha256 mismatch")
    except CapsuleValidationError as exc:
        reasons.append(str(exc))

    # 3. SquadCartridge validation
    try:
        _validate_squad_cartridge(cap.squad_cartridge)
    except CapsuleValidationError as exc:
        reasons.append(str(exc))

    # 4. Verifier spec validation
    try:
        _validate_verifier_spec(cap.verifier_spec)
    except CapsuleValidationError as exc:
        reasons.append(str(exc))

    # 5. Hygiene & airlock scan
    hygiene_target = {
        "title": cap.title,
        "domain_pack": cap.domain_pack,
        "publisher_id": cap.publisher_id,
        "arrival_tablet": cap.arrival_tablet,
        "portal": cap.portal,
        "squad_cartridge": cap.squad_cartridge,
        "verifier_spec": cap.verifier_spec,
    }
    hygiene_report = scan_tablet_hygiene(hygiene_target, forbidden_patterns=forbidden_patterns)
    airlock_report = audit_capsule_airlock(hygiene_target, extra_patterns=forbidden_patterns)
    hygiene_clean = hygiene_report.clean and airlock_report.clean
    if not hygiene_report.clean:
        violations.extend(v.to_dict() for v in hygiene_report.violations)
        reasons.append(f"Hygiene scan failed with {len(hygiene_report.violations)} violation(s)")
    if not airlock_report.clean:
        violations.extend(f.to_dict() for f in airlock_report.findings)
        reasons.append(f"Airlock audit failed with {airlock_report.findings_count} finding(s)")
    if cap.hygiene_attestation.get("clean") is not True:
        reasons.append("hygiene_attestation.clean must be True")
    attestation_digest = cap.hygiene_attestation.get("attestation_sha256")
    if not isinstance(attestation_digest, str) or not _HEX64_RE.match(attestation_digest):
        reasons.append("hygiene_attestation.attestation_sha256 missing or malformed")
    elif attestation_digest != hygiene_report.digest_sha256:
        reasons.append("hygiene_attestation.attestation_sha256 mismatch")
    airlock_digest = cap.hygiene_attestation.get("airlock_audit_sha256")
    if not isinstance(airlock_digest, str) or not _HEX64_RE.match(airlock_digest):
        reasons.append("hygiene_attestation.airlock_audit_sha256 missing or malformed")
    elif airlock_digest != airlock_report.digest_sha256:
        reasons.append("hygiene_attestation.airlock_audit_sha256 mismatch")

    # 6. Section hashes & Merkle root
    if set(cap.section_hashes.keys()) != set(SECTION_NAMES):
        reasons.append(
            f"section_hashes keys mismatch: expected {sorted(SECTION_NAMES)}, got {sorted(cap.section_hashes.keys())}"
        )
    else:
        computed_sections: dict[str, str] = {}
        for sec_name, sec_obj in (
            ("arrival_tablet", cap.arrival_tablet),
            ("portal", cap.portal),
            ("squad_cartridge", cap.squad_cartridge),
            ("verifier_spec", cap.verifier_spec),
        ):
            try:
                sec_hash = _sha256_hex(canonical_json_bytes(sec_obj))
            except CapsuleValidationError:
                sec_hash = ""
            computed_sections[sec_name] = sec_hash
            if cap.section_hashes.get(sec_name) != sec_hash:
                reasons.append(f"section_hashes[{sec_name!r}] mismatch")
        if all(_HEX64_RE.match(h) for h in computed_sections.values()):
            expected_merkle = compute_merkle_root(computed_sections)
            if cap.merkle_root != expected_merkle:
                reasons.append("merkle_root mismatch")

    # 7. Content-addressed capsule_id
    try:
        expected_capsule_id = (
            f"sha256:{_sha256_hex(canonical_json_bytes(cap._unsigned_manifest_dict()))}"
        )
        if not _SHA256_PREFIX_RE.match(cap.capsule_id) or cap.capsule_id != expected_capsule_id:
            reasons.append("capsule_id mismatch")
    except CapsuleValidationError as exc:
        reasons.append(f"capsule_id computation failed: {exc}")

    # 8. Signature verification
    signature_valid = False
    if cap.signature is None:
        if require_signature:
            reasons.append("Missing required signature")
    else:
        alg = cap.signature.get("algorithm")
        kid = cap.signature.get("key_id")
        sig_hex = cap.signature.get("sig_hex")
        if alg != SIGNATURE_ALGORITHM:
            reasons.append(f"Unsupported signature algorithm {alg!r}")
        elif not isinstance(kid, str) or not kid.strip():
            reasons.append("Signature key_id must be a non-empty string")
        elif not isinstance(sig_hex, str) or not _HEX64_RE.match(sig_hex):
            reasons.append("Signature sig_hex must be lowercase 64-char hex")
        elif signing_key is None:
            if require_signature:
                reasons.append("signing_key is required to verify capsule signature")
        else:
            try:
                key_bytes = _to_key_bytes(signing_key)
                expected_sig = hmac.new(
                    key_bytes, cap.signing_payload_bytes(), hashlib.sha256
                ).hexdigest().lower()
                if hmac.compare_digest(expected_sig, sig_hex):
                    signature_valid = True
                else:
                    reasons.append("HMAC-SHA256 signature verification failed")
            except CapsuleValidationError as exc:
                reasons.append(str(exc))

    valid = len(reasons) == 0
    return CapsuleVerificationResult(
        valid=valid,
        status="valid" if valid else "invalid",
        reasons=tuple(reasons),
        violations=tuple(violations),
        capsule_id=cap.capsule_id,
        merkle_root=cap.merkle_root,
        arrival_tablet_bytes=actual_tablet_bytes,
        signature_valid=signature_valid,
        hygiene_clean=hygiene_clean,
    )


def inspect_capsule(capsule: GeniusCapsuleV1 | Mapping[str, Any]) -> CapsuleInspectSummary:
    """Return a structured summary of a ``GeniusCapsuleV1``."""
    cap = capsule if isinstance(capsule, GeniusCapsuleV1) else GeniusCapsuleV1.from_dict(capsule)
    portal_nodes = cap.portal.get("nodes", []) if isinstance(cap.portal, Mapping) else []
    portal_summary = {
        "plan_id": cap.portal.get("plan_id") if isinstance(cap.portal, Mapping) else None,
        "schema_version": cap.portal.get("schema_version") if isinstance(cap.portal, Mapping) else None,
        "node_count": len(portal_nodes) if isinstance(portal_nodes, Sequence) else 0,
        "sha256": cap.portal_sha256,
    }
    squad_summary = {
        "squad_id": cap.squad_cartridge.get("squad_id") or cap.squad_cartridge.get("name"),
        "keys": sorted(cap.squad_cartridge.keys()),
    }
    verifier_summary = {
        "verifier_id": cap.verifier_spec.get("verifier_id"),
        "command": cap.verifier_spec.get("command"),
        "expected_exit_code": cap.verifier_spec.get("expected_exit_code", 0),
        "has_expected_sha256": bool(cap.verifier_spec.get("expected_sha256")),
        "artifact_hash_count": len(cap.verifier_spec.get("artifact_hashes", {}))
        if isinstance(cap.verifier_spec.get("artifact_hashes"), Mapping)
        else 0,
    }
    if cap.signature is None:
        sig_summary: dict[str, Any] = {"signed": False, "algorithm": None, "key_id": None}
    else:
        sig_summary = {
            "signed": True,
            "algorithm": cap.signature.get("algorithm"),
            "key_id": cap.signature.get("key_id"),
        }
    return CapsuleInspectSummary(
        capsule_id=cap.capsule_id,
        schema_version=cap.schema_version,
        title=cap.title,
        domain_pack=cap.domain_pack,
        publisher_id=cap.publisher_id,
        scope=cap.scope,
        created_utc=cap.created_utc,
        arrival_tablet_bytes=cap.arrival_tablet_bytes,
        arrival_tablet_budget_bytes=MAX_ARRIVAL_TABLET_BYTES,
        portal_summary=portal_summary,
        squad_cartridge_summary=squad_summary,
        verifier_spec_summary=verifier_summary,
        merkle_root=cap.merkle_root,
        section_hashes=dict(cap.section_hashes),
        signature_summary=sig_summary,
        hygiene_attestation=copy.deepcopy(cap.hygiene_attestation),
    )


def save_genius_capsule(capsule: GeniusCapsuleV1, path: str | Path) -> int:
    """Atomically write *capsule* to *path* using tempfile + fsync + os.replace."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        capsule.to_dict(),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    ) + "\n"
    raw = payload.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent),
        prefix=f".{dest.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return len(raw)


def load_genius_capsule(path: str | Path) -> GeniusCapsuleV1:
    """Load a ``GeniusCapsuleV1`` from a JSON file."""
    src = Path(path)
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CapsuleValidationError(f"Failed to load capsule from {src}: {exc}") from exc
    return GeniusCapsuleV1.from_dict(data)


def export_genius_capsule(
    capsule: GeniusCapsuleV1,
    output_path: str | Path,
    *,
    scope: str | None = None,
    repo_root: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    peer_repo: str | Path | None = None,
    consent_state: str | None = None,
    raise_on_block: bool = False,
) -> CapsuleExportReceipt:
    """Export *capsule* to *output_path* with fail-closed federation consent enforcement.

    When blocked, writes ZERO bytes to disk.
    """
    eff_scope = scope if scope is not None else capsule.scope
    allowed, eff_consent, reason = check_federation_consent(
        eff_scope,
        repo_root=repo_root,
        global_consent_path=global_consent_path,
        peer_repo=peer_repo,
        consent_state=consent_state,
    )
    if not allowed:
        if raise_on_block:
            raise FederationConsentBlockedError(reason)
        return CapsuleExportReceipt(
            exported=False,
            status="blocked",
            reason=reason,
            scope=eff_scope,
            consent_state=eff_consent,
            capsule_id=capsule.capsule_id,
            output_path=None,
            bytes_written=0,
        )

    written = save_genius_capsule(capsule, output_path)
    return CapsuleExportReceipt(
        exported=True,
        status="exported",
        reason=reason,
        scope=eff_scope,
        consent_state=eff_consent,
        capsule_id=capsule.capsule_id,
        output_path=str(Path(output_path)),
        bytes_written=written,
    )
