"""Federated SmartScript Trust-Score Engine & Fleet-Wide KRL Revocation Propagation Bus.

Pure Python 3.10+ standard library implementation reusing:
- :mod:`fractalpus.fs_atomic` for atomic lock-protected persistence
- :mod:`fractalpus.depot.trust_chain_krl` for KRL parsing & verification
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.trust_chain_krl import (
    TRUST_CHAIN_SCHEMA_VERSION,
    KRLSnapshot,
    parse_krl_snapshot,
    verify_krl_snapshot,
)
from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json

__all__ = [
    "DEFAULT_TRUST_KRL_REL_PATH",
    "DEFAULT_TRUST_MANIFEST_REL_PATHS",
    "DEFAULT_TRUST_STATE_REL_PATH",
    "MIN_HEALTHY_TRUST_SCORE",
    "FederatedKRLPropagationBus",
    "PackTrustAssessment",
    "RepoKRLSyncReceipt",
    "RevocationPropagationResult",
    "TrustScoreSignals",
    "assess_pack_trust",
    "compute_trust_score",
    "extract_trust_signals",
    "merge_krl_revocations",
    "propagate_krl_revocation",
]

DEFAULT_TRUST_KRL_REL_PATH = ".ops/depot/krl.json"
DEFAULT_TRUST_MANIFEST_REL_PATHS: tuple[str, ...] = (
    ".ops/depot/manifest.json",
    ".ops/depot/index.json",
)
DEFAULT_TRUST_STATE_REL_PATH = ".ops/depot/trust_state.json"
MIN_HEALTHY_TRUST_SCORE = 0.90

_WEIGHT_PQC_QUORUM = 0.40
_WEIGHT_SBOM = 0.20
_WEIGHT_PROVENANCE = 0.20
_WEIGHT_CANARY = 0.20

_CANARY_STATUS_SCORES: dict[str, float] = {
    "green": 1.0,
    "pass": 1.0,
    "passed": 1.0,
    "healthy": 1.0,
    "ok": 1.0,
    "degraded": 0.5,
    "warn": 0.5,
    "warning": 0.5,
    "yellow": 0.5,
    "unknown": 0.4,
    "red": 0.0,
    "fail": 0.0,
    "failed": 0.0,
    "unhealthy": 0.0,
    "error": 0.0,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp_unit(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _normalize_key_ids(values: Iterable[str] | None) -> frozenset[str]:
    if not values:
        return frozenset()
    cleaned: set[str] = set()
    for item in values:
        if isinstance(item, str):
            text = item.strip()
            if text:
                cleaned.add(text)
    return frozenset(cleaned)


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _normalize_canary_score(value: str | float | bool | None) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return _clamp_unit(float(value))
    if isinstance(value, str):
        key = value.strip().lower()
        if not key:
            return _CANARY_STATUS_SCORES["unknown"]
        if key in _CANARY_STATUS_SCORES:
            return _CANARY_STATUS_SCORES[key]
        try:
            return _clamp_unit(float(key))
        except ValueError:
            return _CANARY_STATUS_SCORES["unknown"]
    return _CANARY_STATUS_SCORES["unknown"]


@dataclass(frozen=True)
class TrustScoreSignals:
    """Normalized inputs for deterministic SmartScript pack trust scoring."""

    pack_id: str = ""
    signer: str | None = None
    key_id: str | None = None
    pqc_quorum_verified: bool = False
    pqc_verified_count: int | None = None
    pqc_quorum_required: int | None = None
    sbom_passed: bool = False
    provenance_passed: bool = False
    canary_health: str | float | int | bool | None = "unknown"

    @property
    def effective_key_id(self) -> str | None:
        if self.key_id and self.key_id.strip():
            return self.key_id.strip()
        if self.signer and self.signer.strip():
            return self.signer.strip()
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "signer": self.signer,
            "key_id": self.key_id,
            "pqc_quorum_verified": self.pqc_quorum_verified,
            "pqc_verified_count": self.pqc_verified_count,
            "pqc_quorum_required": self.pqc_quorum_required,
            "sbom_passed": self.sbom_passed,
            "provenance_passed": self.provenance_passed,
            "canary_health": self.canary_health,
        }


@dataclass(frozen=True)
class PackTrustAssessment:
    """Deterministic trust-score result and quarantine decision for a pack."""

    pack_id: str
    key_id: str | None
    trust_score: float
    quarantined: bool
    reasons: tuple[str, ...]
    components: dict[str, float] = field(default_factory=dict)
    krl_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "key_id": self.key_id,
            "trust_score": self.trust_score,
            "quarantined": self.quarantined,
            "reasons": list(self.reasons),
            "components": dict(self.components),
            "krl_sha256": self.krl_sha256,
        }


@dataclass(frozen=True)
class RepoKRLSyncReceipt:
    """Receipt describing an atomic KRL revocation sync for one repo."""

    repo_path: str
    krl_path: str
    krl_sha256: str | None
    revoked_key_ids: tuple[str, ...]
    quarantined_pack_ids: tuple[str, ...]
    ok: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path": self.repo_path,
            "krl_path": self.krl_path,
            "krl_sha256": self.krl_sha256,
            "revoked_key_ids": list(self.revoked_key_ids),
            "quarantined_pack_ids": list(self.quarantined_pack_ids),
            "ok": self.ok,
            "error": self.error,
        }


@dataclass(frozen=True)
class RevocationPropagationResult:
    """Aggregate result of propagating a KRL revocation update across repos."""

    ok: bool
    revoked_key_ids: tuple[str, ...]
    krl_sha256: str
    propagated_at: str
    receipts: tuple[RepoKRLSyncReceipt, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "revoked_key_ids": list(self.revoked_key_ids),
            "krl_sha256": self.krl_sha256,
            "propagated_at": self.propagated_at,
            "receipts": [r.to_dict() for r in self.receipts],
        }


def _extract_pqc_ratio(signals: TrustScoreSignals) -> float:
    if (
        signals.pqc_verified_count is not None
        and signals.pqc_quorum_required is not None
        and signals.pqc_quorum_required > 0
    ):
        return _clamp_unit(float(signals.pqc_verified_count) / float(signals.pqc_quorum_required))
    return 1.0 if signals.pqc_quorum_verified else 0.0


def extract_trust_signals(
    target: Any,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> TrustScoreSignals:
    """Extract :class:`TrustScoreSignals` from a ``DepotPackEntry`` or raw mapping."""
    if isinstance(target, Mapping):
        pack_id = str(target.get("pack_id") or target.get("id") or "").strip()
        raw_meta = target.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        signer = target.get("signer") or meta.get("signer")
        key_id = target.get("key_id") or meta.get("key_id") or signer
        merged: dict[str, Any] = {**meta, **target}
    else:
        pack_id = str(getattr(target, "pack_id", "") or "").strip()
        raw_meta = getattr(target, "metadata", None)
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        signer = getattr(target, "signer", None) or meta.get("signer")
        key_id = meta.get("key_id") or signer
        merged = dict(meta)

    if overrides:
        merged.update(overrides)
        if "signer" in overrides:
            signer = overrides["signer"]
        if "key_id" in overrides:
            key_id = overrides["key_id"]

    pqc_verified_raw = merged.get("pqc_verified_count")
    pqc_required_raw = merged.get("pqc_quorum_required")
    pqc_verified_count = int(pqc_verified_raw) if isinstance(pqc_verified_raw, int) and not isinstance(pqc_verified_raw, bool) else None
    pqc_quorum_required = int(pqc_required_raw) if isinstance(pqc_required_raw, int) and not isinstance(pqc_required_raw, bool) else None

    pqc_quorum_verified = bool(
        merged.get("pqc_quorum_verified", False)
        or (
            pqc_verified_count is not None
            and pqc_quorum_required is not None
            and pqc_quorum_required > 0
            and pqc_verified_count >= pqc_quorum_required
        )
    )
    sbom_prov = merged.get("sbom_provenance_passed")
    sbom_passed = bool(merged.get("sbom_passed", sbom_prov if sbom_prov is not None else False))
    provenance_passed = bool(
        merged.get("provenance_passed", sbom_prov if sbom_prov is not None else False)
    )
    canary_health = merged.get("canary_health", "unknown")

    return TrustScoreSignals(
        pack_id=pack_id,
        signer=str(signer).strip() if isinstance(signer, str) and signer.strip() else None,
        key_id=str(key_id).strip() if isinstance(key_id, str) and key_id.strip() else None,
        pqc_quorum_verified=pqc_quorum_verified,
        pqc_verified_count=pqc_verified_count,
        pqc_quorum_required=pqc_quorum_required,
        sbom_passed=sbom_passed,
        provenance_passed=provenance_passed,
        canary_health=canary_health,
    )


def compute_trust_score(
    signals: TrustScoreSignals,
    *,
    krl: KRLSnapshot | Mapping[str, Any] | Path | str | bytes | None = None,
    quarantined_signers: Iterable[str] | None = None,
    krl_secret: bytes | str | None = None,
    krl_trusted_keys: Mapping[str, bytes | str] | None = None,
    require_signed_krl: bool = False,
) -> PackTrustAssessment:
    """Compute a deterministic trust score in ``[0.0, 1.0]`` with fail-closed KRL quarantine."""
    effective_key_id = signals.effective_key_id
    extra_revoked = _normalize_key_ids(quarantined_signers)
    krl_sha256: str | None = None
    krl_revoked: frozenset[str] = frozenset()

    if krl is not None:
        try:
            snapshot = parse_krl_snapshot(krl)
        except (OSError, ValueError, TypeError) as exc:
            return PackTrustAssessment(
                pack_id=signals.pack_id,
                key_id=effective_key_id,
                trust_score=0.0,
                quarantined=True,
                reasons=("krl_invalid", str(exc)),
                components={"pqc_quorum": 0.0, "sbom": 0.0, "provenance": 0.0, "canary": 0.0},
                krl_sha256=None,
            )
        krl_sha256 = snapshot.sha256
        krl_ok, krl_reason = verify_krl_snapshot(
            snapshot,
            secret=krl_secret,
            trusted_keys=krl_trusted_keys,
            require_signature=require_signed_krl,
        )
        if not krl_ok:
            return PackTrustAssessment(
                pack_id=signals.pack_id,
                key_id=effective_key_id,
                trust_score=0.0,
                quarantined=True,
                reasons=(krl_reason,),
                components={"pqc_quorum": 0.0, "sbom": 0.0, "provenance": 0.0, "canary": 0.0},
                krl_sha256=krl_sha256,
            )
        krl_revoked = snapshot.revoked_key_ids

    all_revoked = krl_revoked | extra_revoked
    if effective_key_id and effective_key_id in all_revoked:
        return PackTrustAssessment(
            pack_id=signals.pack_id,
            key_id=effective_key_id,
            trust_score=0.0,
            quarantined=True,
            reasons=("revoked_signer",),
            components={"pqc_quorum": 0.0, "sbom": 0.0, "provenance": 0.0, "canary": 0.0},
            krl_sha256=krl_sha256,
        )

    pqc_ratio = _extract_pqc_ratio(signals)
    sbom_ratio = 1.0 if signals.sbom_passed else 0.0
    prov_ratio = 1.0 if signals.provenance_passed else 0.0
    canary_ratio = _normalize_canary_score(signals.canary_health)

    components = {
        "pqc_quorum": round(pqc_ratio * _WEIGHT_PQC_QUORUM, 6),
        "sbom": round(sbom_ratio * _WEIGHT_SBOM, 6),
        "provenance": round(prov_ratio * _WEIGHT_PROVENANCE, 6),
        "canary": round(canary_ratio * _WEIGHT_CANARY, 6),
    }
    raw_score = sum(components.values())
    score = round(_clamp_unit(raw_score), 6)

    reasons: list[str] = []
    if pqc_ratio < 1.0:
        reasons.append("pqc_quorum_incomplete" if pqc_ratio > 0.0 else "pqc_quorum_missing")
    if sbom_ratio < 1.0:
        reasons.append("sbom_failed")
    if prov_ratio < 1.0:
        reasons.append("provenance_failed")
    if canary_ratio < 1.0:
        reasons.append("canary_degraded" if canary_ratio > 0.0 else "canary_failed")

    return PackTrustAssessment(
        pack_id=signals.pack_id,
        key_id=effective_key_id,
        trust_score=score,
        quarantined=False,
        reasons=tuple(reasons) if reasons else ("ok",),
        components=components,
        krl_sha256=krl_sha256,
    )


def assess_pack_trust(
    entry: Any,
    *,
    krl: KRLSnapshot | Mapping[str, Any] | Path | str | bytes | None = None,
    quarantined_signers: Iterable[str] | None = None,
    overrides: Mapping[str, Any] | None = None,
    krl_secret: bytes | str | None = None,
    krl_trusted_keys: Mapping[str, bytes | str] | None = None,
    require_signed_krl: bool = False,
) -> PackTrustAssessment:
    """Assess trust score and quarantine state for a ``DepotPackEntry`` or mapping."""
    signals = extract_trust_signals(entry, overrides=overrides)
    return compute_trust_score(
        signals,
        krl=krl,
        quarantined_signers=quarantined_signers,
        krl_secret=krl_secret,
        krl_trusted_keys=krl_trusted_keys,
        require_signed_krl=require_signed_krl,
    )


def merge_krl_revocations(
    existing: KRLSnapshot | Mapping[str, Any] | Path | str | bytes | None = None,
    *,
    revoked_key_ids: Iterable[str] = (),
    key_epochs: Mapping[str, Mapping[str, str]] | None = None,
    generated_at: str | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    """Monotonically merge newly revoked key IDs into a KRL snapshot payload."""
    merged_revoked: set[str] = set(_normalize_key_ids(revoked_key_ids))
    merged_epochs: dict[str, dict[str, str]] = {}
    schema_version = TRUST_CHAIN_SCHEMA_VERSION
    effective_expires = expires_at

    if existing is not None:
        snapshot = parse_krl_snapshot(existing)
        schema_version = snapshot.schema_version or TRUST_CHAIN_SCHEMA_VERSION
        merged_revoked.update(snapshot.revoked_key_ids)
        for k, v in snapshot.key_epochs.items():
            merged_epochs[k] = dict(v)
        if effective_expires is None:
            effective_expires = snapshot.expires_at

    if key_epochs:
        for k, v in key_epochs.items():
            merged_epochs[str(k).strip()] = {str(fk): str(fv) for fk, fv in v.items() if fv is not None}

    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "generated_at": generated_at or _utc_now_iso(),
        "revoked_key_ids": sorted(merged_revoked),
        "key_epochs": merged_epochs,
    }
    if effective_expires:
        payload["expires_at"] = effective_expires
    return payload


def _quarantine_manifest_file(
    manifest_path: Path,
    krl_snapshot: KRLSnapshot,
) -> tuple[str, ...]:
    """Update pack trust scores & quarantine flags inside a repo manifest cache atomically."""
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        return ()
    packs = raw.get("packs")
    if not isinstance(packs, list):
        return ()

    quarantined: list[str] = []
    updated_packs: list[Any] = []
    for item in packs:
        if not isinstance(item, Mapping):
            updated_packs.append(item)
            continue
        pack_dict = dict(item)
        assessment = assess_pack_trust(pack_dict, krl=krl_snapshot)
        meta = dict(pack_dict.get("metadata")) if isinstance(pack_dict.get("metadata"), Mapping) else {}
        meta["trust_score"] = assessment.trust_score
        meta["quarantined"] = assessment.quarantined
        meta["trust_reasons"] = list(assessment.reasons)
        meta["krl_sha256"] = assessment.krl_sha256
        pack_dict["metadata"] = meta
        if assessment.quarantined and assessment.pack_id:
            quarantined.append(assessment.pack_id)
        updated_packs.append(pack_dict)

    updated_manifest = dict(raw)
    updated_manifest["packs"] = updated_packs
    atomic_write_json(manifest_path, updated_manifest)
    return tuple(sorted(set(quarantined)))


def propagate_krl_revocation(
    repo_paths: Sequence[Path | str],
    *,
    revoked_key_ids: Iterable[str],
    base_krl: KRLSnapshot | Mapping[str, Any] | Path | str | bytes | None = None,
    krl_rel_path: str = DEFAULT_TRUST_KRL_REL_PATH,
    manifest_rel_paths: Sequence[str] = DEFAULT_TRUST_MANIFEST_REL_PATHS,
    trust_state_rel_path: str = DEFAULT_TRUST_STATE_REL_PATH,
    key_epochs: Mapping[str, Mapping[str, str]] | None = None,
    expires_at: str | None = None,
) -> RevocationPropagationResult:
    """Atomically propagate a KRL revocation update across all enrolled repositories."""
    propagated_at = _utc_now_iso()
    global_revoked = set(_normalize_key_ids(revoked_key_ids))
    if base_krl is not None:
        global_revoked.update(parse_krl_snapshot(base_krl).revoked_key_ids)

    baseline_payload = merge_krl_revocations(
        base_krl,
        revoked_key_ids=global_revoked,
        key_epochs=key_epochs,
        generated_at=propagated_at,
        expires_at=expires_at,
    )
    baseline_sha256 = _canonical_sha256(baseline_payload)

    receipts: list[RepoKRLSyncReceipt] = []
    all_ok = True
    for raw_repo in repo_paths:
        repo_root = Path(raw_repo)
        krl_path = repo_root / krl_rel_path
        try:
            krl_path.parent.mkdir(parents=True, exist_ok=True)
            with atomic_file_lock(krl_path):
                existing_source: Path | Mapping[str, Any] | None = None
                if krl_path.is_file():
                    existing_source = krl_path
                elif base_krl is not None:
                    existing_source = base_krl

                merged_payload = merge_krl_revocations(
                    existing_source,
                    revoked_key_ids=global_revoked,
                    key_epochs=key_epochs,
                    generated_at=propagated_at,
                    expires_at=expires_at,
                )
                atomic_write_json(krl_path, merged_payload)
                repo_snapshot = parse_krl_snapshot(merged_payload)

                quarantined_ids: set[str] = set()
                for rel_manifest in manifest_rel_paths:
                    manifest_path = repo_root / rel_manifest
                    if manifest_path.is_file():
                        quarantined_ids.update(_quarantine_manifest_file(manifest_path, repo_snapshot))

                state_path = repo_root / trust_state_rel_path
                trust_state = {
                    "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
                    "krl_sha256": repo_snapshot.sha256,
                    "revoked_key_ids": sorted(repo_snapshot.revoked_key_ids),
                    "quarantined_pack_ids": sorted(quarantined_ids),
                    "updated_at": propagated_at,
                }
                atomic_write_json(state_path, trust_state)

            receipts.append(
                RepoKRLSyncReceipt(
                    repo_path=str(repo_root),
                    krl_path=str(krl_path),
                    krl_sha256=repo_snapshot.sha256,
                    revoked_key_ids=tuple(sorted(repo_snapshot.revoked_key_ids)),
                    quarantined_pack_ids=tuple(sorted(quarantined_ids)),
                    ok=True,
                )
            )
        except (OSError, ValueError, TypeError) as exc:
            all_ok = False
            receipts.append(
                RepoKRLSyncReceipt(
                    repo_path=str(repo_root),
                    krl_path=str(krl_path),
                    krl_sha256=None,
                    revoked_key_ids=tuple(sorted(global_revoked)),
                    quarantined_pack_ids=(),
                    ok=False,
                    error=str(exc),
                )
            )

    return RevocationPropagationResult(
        ok=all_ok,
        revoked_key_ids=tuple(sorted(global_revoked)),
        krl_sha256=baseline_sha256,
        propagated_at=propagated_at,
        receipts=tuple(receipts),
    )


class FederatedKRLPropagationBus:
    """In-memory fleet bus enrolling repositories for atomic KRL revocation pushes."""

    def __init__(
        self,
        repo_paths: Iterable[Path | str] = (),
        *,
        krl_rel_path: str = DEFAULT_TRUST_KRL_REL_PATH,
        manifest_rel_paths: Sequence[str] = DEFAULT_TRUST_MANIFEST_REL_PATHS,
        trust_state_rel_path: str = DEFAULT_TRUST_STATE_REL_PATH,
    ) -> None:
        self._enrolled: list[Path] = []
        self.krl_rel_path = krl_rel_path
        self.manifest_rel_paths = tuple(manifest_rel_paths)
        self.trust_state_rel_path = trust_state_rel_path
        for path in repo_paths:
            self.enroll(path)

    @property
    def enrolled_repos(self) -> tuple[Path, ...]:
        return tuple(self._enrolled)

    def enroll(self, repo_path: Path | str) -> Path:
        target = Path(repo_path)
        if target not in self._enrolled:
            self._enrolled.append(target)
        return target

    def propagate(
        self,
        revoked_key_ids: Iterable[str],
        *,
        base_krl: KRLSnapshot | Mapping[str, Any] | Path | str | bytes | None = None,
        key_epochs: Mapping[str, Mapping[str, str]] | None = None,
        expires_at: str | None = None,
    ) -> RevocationPropagationResult:
        return propagate_krl_revocation(
            self._enrolled,
            revoked_key_ids=revoked_key_ids,
            base_krl=base_krl,
            krl_rel_path=self.krl_rel_path,
            manifest_rel_paths=self.manifest_rel_paths,
            trust_state_rel_path=self.trust_state_rel_path,
            key_epochs=key_epochs,
            expires_at=expires_at,
        )
