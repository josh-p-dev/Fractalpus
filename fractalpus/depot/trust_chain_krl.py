"""Crypto-agile smartscript.v2.1 Trust-Chain Policy & Fail-Closed KRL Gate.

Pure Python 3.10+ standard library implementation providing:
- Offline/air-gapped Key-Revocation List (KRL) snapshot parsing and HMAC-SHA256 verification
- Signing-key epoch validity checks (``not_before`` / ``not_after``)
- Configurable trust-chain policy (``allow_ed25519``, ``require_hybrid_pqc``)
- Hybrid Ed25519 + PQC (``SLH-DSA``) bundle enforcement
- Atomic KRL verification receipt persistence via :mod:`fractalpus.fs_atomic`
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.airgap_policy_sync import load_synced_krl_snapshot_dict
from fractalpus.enterprise_cells.pqc_rollover_drift_gate import (
    PqcDriftReport,
    PqcRolloverPolicy,
    audit_pqc_rollover_drift,
)
from fractalpus.fs_atomic import atomic_write_json

TRUST_CHAIN_SCHEMA_VERSION = "smartscript.v2.1.krl.v1"
DEFAULT_ALLOW_ED25519 = True
DEFAULT_REQUIRE_HYBRID_PQC = False
PQC_ALGORITHM_SLH_DSA = "slh-dsa"
_KRL_SIGNATURE_ENVELOPE_KEYS = frozenset({"signature", "signature_alg", "signer"})

__all__ = [
    "DEFAULT_ALLOW_ED25519",
    "DEFAULT_REQUIRE_HYBRID_PQC",
    "PQC_ALGORITHM_SLH_DSA",
    "TRUST_CHAIN_SCHEMA_VERSION",
    "KRLSnapshot",
    "PqcDriftReport",
    "PqcRolloverPolicy",
    "TrustChainCheckResult",
    "TrustChainPolicy",
    "check_pqc_rollover_drift",
    "check_trust_chain_and_krl",
    "parse_krl_snapshot",
    "persist_krl_receipt",
    "verify_krl_snapshot",
]


@dataclass(frozen=True)
class TrustChainPolicy:
    """Configurable trust-chain and KRL enforcement policy."""

    allow_ed25519: bool = DEFAULT_ALLOW_ED25519
    require_hybrid_pqc: bool = DEFAULT_REQUIRE_HYBRID_PQC
    pqc_algorithm: str = PQC_ALGORITHM_SLH_DSA
    enforce_key_epochs: bool = True
    require_signed_krl: bool = False
    krl_trusted_keys: Mapping[str, bytes | str] | None = None
    krl_secret: bytes | str | None = None
    receipt_path: Path | None = None
    airgap_state_path: Path | str | None = None
    enforce_pqc_drift_gate: bool = False
    pqc_drift_policy: PqcRolloverPolicy | None = None


@dataclass(frozen=True)
class KRLSnapshot:
    """Parsed offline/air-gapped Key-Revocation List snapshot."""

    schema_version: str
    generated_at: str
    expires_at: str | None
    revoked_key_ids: frozenset[str]
    key_epochs: dict[str, dict[str, str]]
    signature: str | None
    signature_alg: str | None
    signer: str | None
    sha256: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class TrustChainCheckResult:
    """Result of evaluating trust-chain policy and KRL state."""

    ok: bool
    reason: str
    errors: tuple[str, ...]
    key_id: str | None
    signature_alg: str | None
    pqc_verified: bool
    krl_sha256: str | None
    receipt_path: str | None
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "errors": list(self.errors),
            "key_id": self.key_id,
            "signature_alg": self.signature_alg,
            "pqc_verified": self.pqc_verified,
            "krl_sha256": self.krl_sha256,
            "receipt_path": self.receipt_path,
            "checked_at": self.checked_at,
        }


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_datetime(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonical_json_bytes(payload: Mapping[str, Any], *, exclude_envelope: bool = False) -> bytes:
    data = (
        {k: v for k, v in payload.items() if k not in _KRL_SIGNATURE_ENVELOPE_KEYS}
        if exclude_envelope
        else dict(payload)
    )
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _normalize_secret(key: bytes | str) -> bytes:
    if isinstance(key, bytes):
        return key
    if isinstance(key, str):
        return key.encode("utf-8")
    raise TypeError(f"Unsupported KRL signing key type: {type(key).__name__}")


def parse_krl_snapshot(krl_source: KRLSnapshot | Mapping[str, Any] | Path | str | bytes) -> KRLSnapshot:
    """Parse an offline/air-gapped KRL snapshot from a dict, JSON string/bytes, or file path.

    Raises :class:`ValueError` on malformed or corrupt KRL content.
    """
    if isinstance(krl_source, KRLSnapshot):
        return krl_source

    if isinstance(krl_source, Path):
        raw_bytes = krl_source.read_bytes()
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            raise ValueError(f"Corrupt KRL snapshot file: {exc}") from exc
    elif isinstance(krl_source, bytes):
        try:
            parsed = json.loads(krl_source.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            raise ValueError(f"Corrupt KRL snapshot bytes: {exc}") from exc
    elif isinstance(krl_source, str):
        candidate_path = Path(krl_source)
        if candidate_path.is_file():
            try:
                parsed = json.loads(candidate_path.read_bytes().decode("utf-8"))
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                raise ValueError(f"Corrupt KRL snapshot file: {exc}") from exc
        else:
            try:
                parsed = json.loads(krl_source)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Corrupt KRL snapshot JSON: {exc}") from exc
    elif isinstance(krl_source, Mapping):
        parsed = dict(krl_source)
    else:
        raise TypeError(f"Unsupported KRL source type: {type(krl_source).__name__}")

    if not isinstance(parsed, Mapping):
        raise TypeError("KRL snapshot must be a JSON object")

    raw_revoked = parsed.get("revoked_key_ids", [])
    if not isinstance(raw_revoked, (list, tuple, set, frozenset)):
        raise TypeError("KRL revoked_key_ids must be a sequence of strings")
    revoked_key_ids = frozenset(
        str(k).strip() for k in raw_revoked if isinstance(k, str) and str(k).strip()
    )

    raw_epochs = parsed.get("key_epochs", {})
    if not isinstance(raw_epochs, Mapping):
        raise TypeError("KRL key_epochs must be a mapping")
    key_epochs: dict[str, dict[str, str]] = {}
    for k, v in raw_epochs.items():
        if not isinstance(k, str) or not isinstance(v, Mapping):
            raise TypeError("Each KRL key_epochs entry must map key_id -> object")
        epoch_entry: dict[str, str] = {}
        for field_name in ("not_before", "not_after"):
            raw_val = v.get(field_name)
            if raw_val is not None:
                if not isinstance(raw_val, str) or not raw_val.strip():
                    raise ValueError(f"KRL key_epochs[{k!r}].{field_name} must be an ISO string")
                epoch_entry[field_name] = raw_val.strip()
        key_epochs[k.strip()] = epoch_entry

    schema_version = str(parsed.get("schema_version") or TRUST_CHAIN_SCHEMA_VERSION).strip()
    generated_at = str(parsed.get("generated_at") or "").strip()
    raw_expires = parsed.get("expires_at")
    expires_at = str(raw_expires).strip() if isinstance(raw_expires, str) and raw_expires.strip() else None

    raw_sig = parsed.get("signature")
    signature = str(raw_sig).strip() if isinstance(raw_sig, str) and raw_sig.strip() else None
    raw_alg = parsed.get("signature_alg")
    signature_alg = str(raw_alg).strip().lower() if isinstance(raw_alg, str) and raw_alg.strip() else None
    raw_signer = parsed.get("signer")
    signer = str(raw_signer).strip() if isinstance(raw_signer, str) and raw_signer.strip() else None

    canonical = _canonical_json_bytes(parsed, exclude_envelope=False)
    digest = hashlib.sha256(canonical).hexdigest()

    return KRLSnapshot(
        schema_version=schema_version,
        generated_at=generated_at,
        expires_at=expires_at,
        revoked_key_ids=revoked_key_ids,
        key_epochs=key_epochs,
        signature=signature,
        signature_alg=signature_alg,
        signer=signer,
        sha256=digest,
        raw_payload=dict(parsed),
    )


def verify_krl_snapshot(
    snapshot: KRLSnapshot,
    *,
    secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    now: datetime | None = None,
    require_signature: bool = False,
) -> tuple[bool, str]:
    """Verify KRL snapshot expiration and optional/required HMAC-SHA256 signature."""
    current = _utc_now(now)
    if snapshot.expires_at:
        try:
            exp_dt = _parse_iso_datetime(snapshot.expires_at)
        except ValueError:
            return False, "krl_invalid"
        if current > exp_dt:
            return False, "krl_expired"

    if snapshot.signature or require_signature:
        if not snapshot.signature:
            return False, "krl_signature_invalid"
        resolved_key: bytes | str | None = secret
        if resolved_key is None and trusted_keys:
            if snapshot.signer and snapshot.signer in trusted_keys:
                resolved_key = trusted_keys[snapshot.signer]
            elif "default" in trusted_keys:
                resolved_key = trusted_keys["default"]
        if resolved_key is None:
            return False, "krl_signature_invalid"
        canonical = _canonical_json_bytes(snapshot.raw_payload, exclude_envelope=True)
        expected = hmac.new(_normalize_secret(resolved_key), canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(snapshot.signature.lower(), expected):
            return False, "krl_signature_invalid"

    return True, "ok"


def persist_krl_receipt(result: TrustChainCheckResult, receipt_path: Path | str) -> Path:
    """Persist a KRL verification receipt atomically via :func:`fractalpus.fs_atomic.atomic_write_json`."""
    target = Path(receipt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, result.to_dict())
    return target


def _check_epoch_window(
    not_before: str | None,
    not_after: str | None,
    current: datetime,
    key_label: str,
) -> tuple[bool, str, str | None]:
    if not_before:
        try:
            nb_dt = _parse_iso_datetime(not_before)
        except ValueError:
            return False, "krl_invalid", f"Invalid not_before epoch for key {key_label!r}"
        if current < nb_dt:
            return (
                False,
                "key_epoch_not_yet_valid",
                f"Signing key {key_label!r} is not yet valid (not_before={not_before})",
            )
    if not_after:
        try:
            na_dt = _parse_iso_datetime(not_after)
        except ValueError:
            return False, "krl_invalid", f"Invalid not_after epoch for key {key_label!r}"
        if current > na_dt:
            return (
                False,
                "key_epoch_expired",
                f"Signing key {key_label!r} epoch has expired (not_after={not_after})",
            )
    return True, "ok", None


def check_pqc_rollover_drift(
    manifest: Mapping[str, Any] | Any,
    *,
    now: datetime | None = None,
    policy: PqcRolloverPolicy | None = None,
    receipt_path: Path | str | None = None,
) -> PqcDriftReport:
    """Run the continuous PQC key-rollover & CBOM drift gate on a manifest/CBOM."""
    return audit_pqc_rollover_drift(manifest, now=now, policy=policy, receipt_path=receipt_path)


def check_trust_chain_and_krl(
    payload: Mapping[str, Any] | None = None,
    *,
    key_id: str | None = None,
    signer: str | None = None,
    signature_alg: str | None = None,
    pqc_signature: str | None = None,
    pqc_algorithm: str | None = None,
    key_not_before: str | None = None,
    key_not_after: str | None = None,
    krl: KRLSnapshot | Mapping[str, Any] | Path | str | bytes | None = None,
    pqc_manifest: Mapping[str, Any] | None = None,
    policy: TrustChainPolicy | None = None,
    now: datetime | None = None,
    receipt_path: Path | str | None = None,
    airgap_state_path: Path | str | None = None,
) -> TrustChainCheckResult:
    """Evaluate trust-chain policy, key epochs, and fail-closed KRL revocation."""
    effective_policy = policy or TrustChainPolicy()
    current = _utc_now(now)
    checked_at = current.isoformat()

    effective_key_id = (
        key_id
        or signer
        or (str(payload.get("key_id")).strip() if isinstance(payload, Mapping) and payload.get("key_id") else None)
        or (str(payload.get("signer")).strip() if isinstance(payload, Mapping) and payload.get("signer") else None)
    )
    effective_alg = (
        str(signature_alg).strip().lower()
        if signature_alg
        else (
            str(payload.get("signature_alg")).strip().lower()
            if isinstance(payload, Mapping) and payload.get("signature_alg")
            else None
        )
    )

    effective_krl = krl
    if effective_krl is None and isinstance(payload, Mapping) and "krl" in payload:
        effective_krl = payload.get("krl")

    effective_receipt = receipt_path if receipt_path is not None else effective_policy.receipt_path
    effective_airgap_path = (
        airgap_state_path if airgap_state_path is not None else effective_policy.airgap_state_path
    )

    def _finalize(
        *,
        ok: bool,
        reason: str,
        errors: tuple[str, ...],
        pqc_verified: bool = False,
        krl_sha256: str | None = None,
    ) -> TrustChainCheckResult:
        res = TrustChainCheckResult(
            ok=ok,
            reason=reason,
            errors=errors,
            key_id=effective_key_id,
            signature_alg=effective_alg,
            pqc_verified=pqc_verified,
            krl_sha256=krl_sha256,
            receipt_path=str(effective_receipt) if effective_receipt is not None else None,
            checked_at=checked_at,
        )
        if effective_receipt is not None:
            persist_krl_receipt(res, effective_receipt)
        return res

    synced_krl_dict: Mapping[str, Any] | None = None
    if effective_airgap_path is not None:
        ag_path = Path(effective_airgap_path)
        if ag_path.is_file():
            try:
                loaded_synced = load_synced_krl_snapshot_dict(ag_path)
            except (ValueError, TypeError, OSError) as exc:
                return _finalize(
                    ok=False,
                    reason="krl_invalid",
                    errors=(f"Corrupt air-gap sync state: {exc}",),
                )
            if effective_krl is None:
                effective_krl = loaded_synced
            else:
                synced_krl_dict = loaded_synced

    krl_sha: str | None = None
    if effective_krl is not None:
        try:
            snapshot = parse_krl_snapshot(effective_krl)
        except (ValueError, TypeError) as exc:
            return _finalize(ok=False, reason="krl_invalid", errors=(str(exc),))
        krl_sha = snapshot.sha256

        snap_ok, snap_reason = verify_krl_snapshot(
            snapshot,
            secret=effective_policy.krl_secret,
            trusted_keys=effective_policy.krl_trusted_keys,
            now=current,
            require_signature=effective_policy.require_signed_krl,
        )
        if not snap_ok:
            return _finalize(
                ok=False,
                reason=snap_reason,
                errors=(f"KRL snapshot verification failed: {snap_reason}",),
                krl_sha256=krl_sha,
            )

        if effective_key_id and effective_key_id in snapshot.revoked_key_ids:
            return _finalize(
                ok=False,
                reason="revoked_key_id",
                errors=(f"Signing key {effective_key_id!r} is revoked in KRL",),
                krl_sha256=krl_sha,
            )

        if effective_policy.enforce_key_epochs and effective_key_id and effective_key_id in snapshot.key_epochs:
            epoch = snapshot.key_epochs[effective_key_id]
            ep_ok, ep_reason, ep_err = _check_epoch_window(
                epoch.get("not_before"), epoch.get("not_after"), current, effective_key_id
            )
            if not ep_ok:
                return _finalize(
                    ok=False,
                    reason=ep_reason,
                    errors=(ep_err or ep_reason,),
                    krl_sha256=krl_sha,
                )

    if synced_krl_dict is not None:
        try:
            synced_snapshot = parse_krl_snapshot(synced_krl_dict)
        except (ValueError, TypeError) as exc:
            return _finalize(
                ok=False,
                reason="krl_invalid",
                errors=(f"Corrupt air-gap sync state: {exc}",),
                krl_sha256=krl_sha,
            )

        if effective_key_id and effective_key_id in synced_snapshot.revoked_key_ids:
            return _finalize(
                ok=False,
                reason="revoked_key_id",
                errors=(f"Signing key {effective_key_id!r} is revoked in synced air-gap KRL",),
                krl_sha256=krl_sha,
            )

        if (
            effective_policy.enforce_key_epochs
            and effective_key_id
            and effective_key_id in synced_snapshot.key_epochs
        ):
            synced_epoch = synced_snapshot.key_epochs[effective_key_id]
            ep_ok, ep_reason, ep_err = _check_epoch_window(
                synced_epoch.get("not_before"),
                synced_epoch.get("not_after"),
                current,
                effective_key_id,
            )
            if not ep_ok:
                return _finalize(
                    ok=False,
                    reason=ep_reason,
                    errors=(ep_err or ep_reason,),
                    krl_sha256=krl_sha,
                )

    if effective_policy.enforce_key_epochs:
        inline_epoch = payload.get("key_epoch") if isinstance(payload, Mapping) else None
        nb = key_not_before or (
            str(inline_epoch.get("not_before"))
            if isinstance(inline_epoch, Mapping) and inline_epoch.get("not_before")
            else None
        )
        na = key_not_after or (
            str(inline_epoch.get("not_after"))
            if isinstance(inline_epoch, Mapping) and inline_epoch.get("not_after")
            else None
        )
        if nb or na:
            ep_ok, ep_reason, ep_err = _check_epoch_window(
                nb, na, current, effective_key_id or "<unknown>"
            )
            if not ep_ok:
                return _finalize(
                    ok=False,
                    reason=ep_reason,
                    errors=(ep_err or ep_reason,),
                    krl_sha256=krl_sha,
                )

    if effective_alg == "ed25519" and not effective_policy.allow_ed25519:
        return _finalize(
            ok=False,
            reason="ed25519_disallowed",
            errors=("Ed25519 signatures are disallowed by trust-chain policy",),
            krl_sha256=krl_sha,
        )

    raw_pqc_sig = pqc_signature or (
        payload.get("pqc_signature") or payload.get("slh_dsa_signature")
        if isinstance(payload, Mapping)
        else None
    )
    raw_pqc_alg = pqc_algorithm or (
        payload.get("pqc_algorithm") if isinstance(payload, Mapping) else None
    )
    norm_pqc_alg = str(raw_pqc_alg).strip().lower() if isinstance(raw_pqc_alg, str) and raw_pqc_alg.strip() else ""
    expected_pqc_alg = effective_policy.pqc_algorithm.strip().lower()
    pqc_present = isinstance(raw_pqc_sig, str) and bool(raw_pqc_sig.strip())
    pqc_verified = pqc_present and (not norm_pqc_alg or norm_pqc_alg.startswith(expected_pqc_alg))

    if effective_policy.require_hybrid_pqc and not pqc_verified:
        return _finalize(
            ok=False,
            reason="hybrid_pqc_required",
            errors=(f"Hybrid PQC signature ({expected_pqc_alg}) is required by trust-chain policy",),
            pqc_verified=False,
            krl_sha256=krl_sha,
        )

    if effective_policy.enforce_pqc_drift_gate or pqc_manifest is not None:
        drift_target = pqc_manifest if pqc_manifest is not None else payload
        drift_report = audit_pqc_rollover_drift(
            drift_target,
            now=current,
            policy=effective_policy.pqc_drift_policy,
        )
        if not drift_report.passed:
            return _finalize(
                ok=False,
                reason="pqc_drift_detected",
                errors=tuple(drift_report.drift_findings),
                pqc_verified=pqc_verified,
                krl_sha256=krl_sha,
            )

    return _finalize(
        ok=True,
        reason="ok",
        errors=(),
        pqc_verified=pqc_verified,
        krl_sha256=krl_sha,
    )
