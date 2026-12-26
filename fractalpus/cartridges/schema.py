"""Data schemas and canonical serialization helpers for portable domain cartridges.

Pure Python 3.10+ stdlib plus Fractalpus canonical hashing SSOT.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from fractalpus.topology_ledger import canonical_json_sha256

CARTRIDGE_SCHEMA_VERSION: str = "1.0"
CARTRIDGE_FILE_SUFFIX: str = ".fractalpus-cartridge.json"
CARTRIDGE_MERKLE_SECTIONS: tuple[str, ...] = (
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
)

__all__ = [
    "CARTRIDGE_SCHEMA_VERSION",
    "CARTRIDGE_FILE_SUFFIX",
    "CARTRIDGE_MERKLE_SECTIONS",
    "PrivacyScrubReport",
    "CartridgeVerificationViolation",
    "CartridgeVerificationResult",
    "CartridgeImportReport",
    "CartridgeV1",
    "atomic_write_json",
]


def _coerce_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw)
    return (str(raw),)


def _coerce_dict_tuple(raw: Any) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        return ()
    items: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            items.append(dict(item))
    return tuple(items)


def _coerce_str_int_dict(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): int(v) for k, v in raw.items()}


@dataclass(frozen=True)
class PrivacyScrubReport:
    """Summary of privacy redactions and stripped keys applied during packaging."""

    redactions_count: int = 0
    categories: dict[str, int] = field(default_factory=dict)
    removed_keys: tuple[str, ...] = ()
    rules_applied: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "redactions_count": int(self.redactions_count),
            "categories": dict(sorted(self.categories.items())),
            "removed_keys": list(self.removed_keys),
            "rules_applied": list(self.rules_applied),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> PrivacyScrubReport:
        if not isinstance(data, Mapping):
            return cls()
        return cls(
            redactions_count=int(data.get("redactions_count", 0)),
            categories=_coerce_str_int_dict(data.get("categories")),
            removed_keys=_coerce_str_tuple(data.get("removed_keys")),
            rules_applied=_coerce_str_tuple(data.get("rules_applied")),
        )


@dataclass(frozen=True)
class CartridgeVerificationViolation:
    """Single structural, hash, privacy, or security violation in a cartridge."""

    code: str
    path: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": str(self.code),
            "path": str(self.path),
            "detail": str(self.detail),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CartridgeVerificationViolation:
        return cls(
            code=str(data.get("code", "")),
            path=str(data.get("path", "$")),
            detail=str(data.get("detail", "")),
        )


@dataclass(frozen=True)
class CartridgeVerificationResult:
    """Fail-closed verification outcome for a portable domain cartridge."""

    ok: bool
    bundle_sha256: str = ""
    expected_sha256: str = ""
    violations: tuple[CartridgeVerificationViolation | dict[str, str], ...] = ()
    checked_counts: dict[str, int] = field(default_factory=dict)
    latency_ms: float = 0.0
    signature_valid: bool | None = None
    merkle_valid: bool | None = None
    witness_replay_ok: bool | None = None
    privacy_clean: bool = True

    def to_dict(self) -> dict[str, Any]:
        serialized_violations: list[dict[str, str]] = []
        for item in self.violations:
            if isinstance(item, CartridgeVerificationViolation):
                serialized_violations.append(item.to_dict())
            elif isinstance(item, Mapping):
                serialized_violations.append(
                    {
                        "code": str(item.get("code", "")),
                        "path": str(item.get("path", "$")),
                        "detail": str(item.get("detail", "")),
                    }
                )
            else:
                serialized_violations.append(
                    {"code": "UNKNOWN", "path": "$", "detail": str(item)}
                )
        return {
            "ok": bool(self.ok),
            "bundle_sha256": str(self.bundle_sha256),
            "expected_sha256": str(self.expected_sha256),
            "violations": serialized_violations,
            "checked_counts": dict(sorted(self.checked_counts.items())),
            "latency_ms": float(self.latency_ms),
            "signature_valid": None if self.signature_valid is None else bool(self.signature_valid),
            "merkle_valid": None if self.merkle_valid is None else bool(self.merkle_valid),
            "witness_replay_ok": (
                None if self.witness_replay_ok is None else bool(self.witness_replay_ok)
            ),
            "privacy_clean": bool(self.privacy_clean),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CartridgeVerificationResult:
        raw_violations = data.get("violations", ())
        parsed_violations: list[CartridgeVerificationViolation] = []
        if isinstance(raw_violations, (list, tuple)):
            for item in raw_violations:
                if isinstance(item, CartridgeVerificationViolation):
                    parsed_violations.append(item)
                elif isinstance(item, Mapping):
                    parsed_violations.append(CartridgeVerificationViolation.from_dict(item))
        sig_valid = data.get("signature_valid")
        merkle_valid = data.get("merkle_valid")
        witness_ok = data.get("witness_replay_ok")
        return cls(
            ok=bool(data.get("ok", False)),
            bundle_sha256=str(data.get("bundle_sha256", "")),
            expected_sha256=str(data.get("expected_sha256", "")),
            violations=tuple(parsed_violations),
            checked_counts=_coerce_str_int_dict(data.get("checked_counts")),
            latency_ms=float(data.get("latency_ms", 0.0)),
            signature_valid=None if sig_valid is None else bool(sig_valid),
            merkle_valid=None if merkle_valid is None else bool(merkle_valid),
            witness_replay_ok=None if witness_ok is None else bool(witness_ok),
            privacy_clean=bool(data.get("privacy_clean", True)),
        )


@dataclass(frozen=True)
class CartridgeImportReport:
    """Receipt report describing a verified cartridge import operation."""

    ok: bool
    cartridge_id: str
    bundle_sha256: str
    target_repo_root: str
    strategy: str
    overlays_added: int = 0
    overlays_updated: int = 0
    overlays_skipped: int = 0
    squads_added: int = 0
    squads_updated: int = 0
    squads_skipped: int = 0
    smartscripts_added: int = 0
    smartscripts_updated: int = 0
    smartscripts_skipped: int = 0
    probes_added: int = 0
    probes_updated: int = 0
    probes_skipped: int = 0
    receipt_path: str = ""
    imported_utc: str = ""
    violations: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "cartridge_id": str(self.cartridge_id),
            "bundle_sha256": str(self.bundle_sha256),
            "target_repo_root": str(self.target_repo_root),
            "strategy": str(self.strategy),
            "overlays_added": int(self.overlays_added),
            "overlays_updated": int(self.overlays_updated),
            "overlays_skipped": int(self.overlays_skipped),
            "squads_added": int(self.squads_added),
            "squads_updated": int(self.squads_updated),
            "squads_skipped": int(self.squads_skipped),
            "smartscripts_added": int(self.smartscripts_added),
            "smartscripts_updated": int(self.smartscripts_updated),
            "smartscripts_skipped": int(self.smartscripts_skipped),
            "probes_added": int(self.probes_added),
            "probes_updated": int(self.probes_updated),
            "probes_skipped": int(self.probes_skipped),
            "receipt_path": str(self.receipt_path),
            "imported_utc": str(self.imported_utc),
            "violations": [dict(v) for v in self.violations],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CartridgeImportReport:
        raw_violations = data.get("violations", ())
        violations: list[dict[str, str]] = []
        if isinstance(raw_violations, (list, tuple)):
            for item in raw_violations:
                if isinstance(item, Mapping):
                    violations.append(
                        {
                            "code": str(item.get("code", "")),
                            "path": str(item.get("path", "$")),
                            "detail": str(item.get("detail", "")),
                        }
                    )
        return cls(
            ok=bool(data.get("ok", False)),
            cartridge_id=str(data.get("cartridge_id", "")),
            bundle_sha256=str(data.get("bundle_sha256", "")),
            target_repo_root=str(data.get("target_repo_root", "")),
            strategy=str(data.get("strategy", "")),
            overlays_added=int(data.get("overlays_added", 0)),
            overlays_updated=int(data.get("overlays_updated", 0)),
            overlays_skipped=int(data.get("overlays_skipped", 0)),
            squads_added=int(data.get("squads_added", 0)),
            squads_updated=int(data.get("squads_updated", 0)),
            squads_skipped=int(data.get("squads_skipped", 0)),
            smartscripts_added=int(data.get("smartscripts_added", 0)),
            smartscripts_updated=int(data.get("smartscripts_updated", 0)),
            smartscripts_skipped=int(data.get("smartscripts_skipped", 0)),
            probes_added=int(data.get("probes_added", 0)),
            probes_updated=int(data.get("probes_updated", 0)),
            probes_skipped=int(data.get("probes_skipped", 0)),
            receipt_path=str(data.get("receipt_path", "")),
            imported_utc=str(data.get("imported_utc", "")),
            violations=tuple(violations),
        )


@dataclass(frozen=True)
class CartridgeV1:
    """Portable, scrubbed, SHA-256-sealed Fractalpus domain cartridge (v1.0)."""

    schema_version: str = CARTRIDGE_SCHEMA_VERSION
    cartridge_id: str = ""
    name: str = ""
    version: str = "1.0.0"
    created_utc: str = ""
    source_stack: tuple[str, ...] = ()
    domain_tags: tuple[str, ...] = ()
    overlays: tuple[dict[str, Any], ...] = ()
    squads: tuple[dict[str, Any], ...] = ()
    smartscripts: tuple[dict[str, Any], ...] = ()
    invariant_probes: tuple[dict[str, Any], ...] = ()
    privacy_scrub_report: PrivacyScrubReport = field(default_factory=PrivacyScrubReport)
    provenance: dict[str, Any] = field(default_factory=dict)
    bundle_sha256: str = ""
    merkle_root: str = ""
    merkle_proofs: tuple[dict[str, Any], ...] = ()
    ast_witnesses: tuple[dict[str, Any], ...] = ()
    signature: dict[str, Any] | None = None

    def _payload_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": str(self.schema_version),
            "cartridge_id": str(self.cartridge_id),
            "name": str(self.name),
            "version": str(self.version),
            "created_utc": str(self.created_utc),
            "source_stack": list(self.source_stack),
            "domain_tags": list(self.domain_tags),
            "overlays": [dict(item) for item in self.overlays],
            "squads": [dict(item) for item in self.squads],
            "smartscripts": [dict(item) for item in self.smartscripts],
            "invariant_probes": [dict(item) for item in self.invariant_probes],
            "privacy_scrub_report": self.privacy_scrub_report.to_dict(),
            "provenance": dict(self.provenance),
        }
        if self.merkle_root:
            payload["merkle_root"] = str(self.merkle_root)
        if self.merkle_proofs:
            payload["merkle_proofs"] = [dict(item) for item in self.merkle_proofs]
        if self.ast_witnesses:
            payload["ast_witnesses"] = [dict(item) for item in self.ast_witnesses]
        return payload

    def compute_bundle_sha256(self) -> str:
        return canonical_json_sha256(self._payload_dict())

    def verify_bundle_sha256(self) -> bool:
        return bool(self.bundle_sha256) and self.bundle_sha256 == self.compute_bundle_sha256()

    def signing_bytes(self) -> bytes:
        """Canonical UTF-8 JSON bytes bound by detached cartridge signatures."""
        signing_obj = {
            **self._payload_dict(),
            "bundle_sha256": str(self.bundle_sha256),
            "merkle_root": str(self.merkle_root),
        }
        return json.dumps(
            signing_obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_dict()
        payload["bundle_sha256"] = str(self.bundle_sha256)
        if self.signature is not None:
            payload["signature"] = dict(self.signature)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CartridgeV1:
        raw_scrub = data.get("privacy_scrub_report")
        scrub_report = (
            raw_scrub
            if isinstance(raw_scrub, PrivacyScrubReport)
            else PrivacyScrubReport.from_dict(raw_scrub if isinstance(raw_scrub, Mapping) else None)
        )
        raw_provenance = data.get("provenance")
        provenance = dict(raw_provenance) if isinstance(raw_provenance, Mapping) else {}
        raw_sig = data.get("signature")
        signature = dict(raw_sig) if isinstance(raw_sig, Mapping) else None
        return cls(
            schema_version=str(data.get("schema_version", CARTRIDGE_SCHEMA_VERSION)),
            cartridge_id=str(data.get("cartridge_id", "")),
            name=str(data.get("name", "")),
            version=str(data.get("version", "1.0.0")),
            created_utc=str(data.get("created_utc", "")),
            source_stack=_coerce_str_tuple(data.get("source_stack")),
            domain_tags=_coerce_str_tuple(data.get("domain_tags")),
            overlays=_coerce_dict_tuple(data.get("overlays")),
            squads=_coerce_dict_tuple(data.get("squads")),
            smartscripts=_coerce_dict_tuple(data.get("smartscripts")),
            invariant_probes=_coerce_dict_tuple(data.get("invariant_probes")),
            privacy_scrub_report=scrub_report,
            provenance=provenance,
            bundle_sha256=str(data.get("bundle_sha256", "")),
            merkle_root=str(data.get("merkle_root", "")),
            merkle_proofs=_coerce_dict_tuple(data.get("merkle_proofs")),
            ast_witnesses=_coerce_dict_tuple(data.get("ast_witnesses")),
            signature=signature,
        )


def atomic_write_json(path: Path | str, data: Mapping[str, Any]) -> Path:
    """Atomically write UTF-8 sorted-keys JSON with a trailing newline."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(data), sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target
