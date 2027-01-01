"""Offline / air-gapped PQC-signed policy & KRL bundle sync.

Pure Python 3.10+ standard library implementation with zero network calls and
BOM-less atomic state writes via :func:`fractalpus.fs_atomic.atomic_write_json`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.security.cnsa2_digest import hash_bytes, verify_digest
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_MALFORMED_ENVELOPE,
    ERR_SIGNATURE_INVALID,
    KeyPair,
    SignatureEnvelopeV2,
    sign_envelope,
    verify_envelope,
)

AIRGAP_BUNDLE_SCHEMA_VERSION: Final[str] = "fractalpus.airgap.policy_bundle.v1"
AIRGAP_STATE_SCHEMA_VERSION: Final[str] = "fractalpus.airgap.sync_state.v1"

ERR_KRL_ROLLBACK_BLOCKED: Final[str] = "KRL_ROLLBACK_BLOCKED"
ERR_MALFORMED_BUNDLE: Final[str] = "MALFORMED_BUNDLE"

__all__ = [
    "AIRGAP_BUNDLE_SCHEMA_VERSION",
    "AIRGAP_STATE_SCHEMA_VERSION",
    "ERR_DEPRECATED_ALG_BLOCKED",
    "ERR_KRL_ROLLBACK_BLOCKED",
    "ERR_MALFORMED_BUNDLE",
    "ERR_SIGNATURE_INVALID",
    "AirGapPolicyBundle",
    "AirGapSyncResult",
    "AirGapSyncState",
    "build_airgap_policy_bundle",
    "load_airgap_sync_state",
    "load_synced_krl_snapshot_dict",
    "sync_airgap_policy_bundle",
    "verify_airgap_policy_bundle",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _coerce_now(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        return _parse_utc_iso(now)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    raise TypeError(f"Unsupported 'now' type: {type(now).__name__}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_json_bytes(body: Mapping[str, Any]) -> bytes:
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _build_body_dict(
    *,
    schema_version: str,
    org_id: str,
    bundle_id: str,
    epoch: int,
    generated_at: str,
    expires_at: str | None,
    policy: Mapping[str, Any],
    krl: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "org_id": org_id,
        "bundle_id": bundle_id,
        "epoch": epoch,
        "generated_at": generated_at,
        "expires_at": expires_at,
        "policy": dict(policy),
        "krl": dict(krl),
    }


def _validate_krl_mapping(krl: Any) -> dict[str, Any]:
    if not isinstance(krl, Mapping):
        raise TypeError("krl must be a mapping")
    normalized = dict(krl)
    revoked = normalized.get("revoked_key_ids")
    if revoked is not None:
        if not isinstance(revoked, (list, tuple, set)):
            raise ValueError("krl.revoked_key_ids must be a list of strings")
        for item in revoked:
            if not isinstance(item, str) or not item:
                raise ValueError("krl.revoked_key_ids entries must be non-empty strings")
    key_epochs = normalized.get("key_epochs")
    if key_epochs is not None:
        if not isinstance(key_epochs, Mapping):
            raise ValueError("krl.key_epochs must be a mapping")
        for key, val in key_epochs.items():
            if not isinstance(key, str) or not key or not _is_strict_int(val):
                raise ValueError("krl.key_epochs must map non-empty strings to integers")
    return normalized


@dataclass(frozen=True)
class AirGapPolicyBundle:
    """PQC-signed offline policy and KRL bundle."""

    schema_version: str
    org_id: str
    bundle_id: str
    epoch: int
    generated_at: str
    expires_at: str | None
    policy: dict[str, Any]
    krl: dict[str, Any]
    payload_sha384: str
    signature_envelope: dict[str, Any]

    def canonical_body_bytes(self) -> bytes:
        body = _build_body_dict(
            schema_version=self.schema_version,
            org_id=self.org_id,
            bundle_id=self.bundle_id,
            epoch=self.epoch,
            generated_at=self.generated_at,
            expires_at=self.expires_at,
            policy=self.policy,
            krl=self.krl,
        )
        return _canonical_json_bytes(body)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "org_id": self.org_id,
            "bundle_id": self.bundle_id,
            "epoch": self.epoch,
            "generated_at": self.generated_at,
            "expires_at": self.expires_at,
            "policy": dict(self.policy),
            "krl": dict(self.krl),
            "payload_sha384": self.payload_sha384,
            "signature_envelope": dict(self.signature_envelope),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AirGapPolicyBundle:
        if not isinstance(data, Mapping):
            raise TypeError("Bundle payload must be a mapping")

        schema_version = data.get("schema_version")
        if schema_version != AIRGAP_BUNDLE_SCHEMA_VERSION:
            raise ValueError(f"Unsupported bundle schema_version: {schema_version!r}")

        org_id = data.get("org_id")
        if not isinstance(org_id, str) or not org_id.strip():
            raise ValueError("Missing or invalid bundle field: org_id")

        bundle_id = data.get("bundle_id")
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            raise ValueError("Missing or invalid bundle field: bundle_id")

        epoch = data.get("epoch")
        if not _is_strict_int(epoch) or epoch < 1:
            raise ValueError("bundle epoch must be an integer >= 1")

        generated_at = data.get("generated_at")
        if not isinstance(generated_at, str) or not generated_at.strip():
            raise ValueError("Missing or invalid bundle field: generated_at")

        expires_at = data.get("expires_at")
        if expires_at is not None and (not isinstance(expires_at, str) or not expires_at.strip()):
            raise ValueError("Invalid bundle field: expires_at")

        policy = data.get("policy")
        if not isinstance(policy, Mapping):
            raise TypeError("Missing or invalid bundle field: policy")

        krl = _validate_krl_mapping(data.get("krl"))

        payload_sha384 = data.get("payload_sha384")
        if not isinstance(payload_sha384, str) or not payload_sha384.strip():
            raise ValueError("Missing or invalid bundle field: payload_sha384")

        signature_envelope = data.get("signature_envelope")
        if not isinstance(signature_envelope, Mapping):
            raise TypeError("Missing or invalid bundle field: signature_envelope")

        return cls(
            schema_version=schema_version,
            org_id=org_id,
            bundle_id=bundle_id,
            epoch=epoch,
            generated_at=generated_at,
            expires_at=expires_at,
            policy=dict(policy),
            krl=krl,
            payload_sha384=payload_sha384,
            signature_envelope=dict(signature_envelope),
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> AirGapPolicyBundle:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        parsed = json.loads(text)
        return cls.from_dict(parsed)


@dataclass(frozen=True)
class AirGapSyncState:
    """Persisted monotonic sync state for air-gapped policy and KRL bundles."""

    schema_version: str
    last_epoch_by_org: dict[str, int]
    max_epoch: int
    revoked_key_ids: tuple[str, ...]
    key_epochs: dict[str, int]
    policies_by_org: dict[str, dict[str, Any]]
    last_bundle_sha384: str | None
    last_bundle_id: str | None
    synced_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "last_epoch_by_org": dict(self.last_epoch_by_org),
            "max_epoch": self.max_epoch,
            "revoked_key_ids": sorted(set(self.revoked_key_ids)),
            "key_epochs": dict(self.key_epochs),
            "policies_by_org": {k: dict(v) for k, v in self.policies_by_org.items()},
            "last_bundle_sha384": self.last_bundle_sha384,
            "last_bundle_id": self.last_bundle_id,
            "synced_at": self.synced_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AirGapSyncState:
        if not isinstance(data, Mapping):
            raise TypeError("Sync state payload must be a mapping")

        schema_version = data.get("schema_version")
        if schema_version != AIRGAP_STATE_SCHEMA_VERSION:
            raise ValueError(f"Unsupported sync state schema_version: {schema_version!r}")

        raw_epochs = data.get("last_epoch_by_org")
        if not isinstance(raw_epochs, Mapping):
            raise TypeError("Invalid sync state field: last_epoch_by_org")
        last_epoch_by_org: dict[str, int] = {}
        for org, ep in raw_epochs.items():
            if not isinstance(org, str) or not org or not _is_strict_int(ep) or ep < 0:
                raise ValueError("Invalid entry in last_epoch_by_org")
            last_epoch_by_org[org] = ep

        max_epoch = data.get("max_epoch")
        if not _is_strict_int(max_epoch) or max_epoch < 0:
            raise ValueError("Invalid sync state field: max_epoch")

        raw_revoked = data.get("revoked_key_ids")
        if not isinstance(raw_revoked, (list, tuple, set)):
            raise TypeError("Invalid sync state field: revoked_key_ids")
        revoked_list: list[str] = []
        for item in raw_revoked:
            if not isinstance(item, str) or not item:
                raise ValueError("Invalid entry in revoked_key_ids")
            revoked_list.append(item)

        raw_key_epochs = data.get("key_epochs")
        if not isinstance(raw_key_epochs, Mapping):
            raise TypeError("Invalid sync state field: key_epochs")
        key_epochs: dict[str, int] = {}
        for key, ep in raw_key_epochs.items():
            if not isinstance(key, str) or not key or not _is_strict_int(ep):
                raise ValueError("Invalid entry in key_epochs")
            key_epochs[key] = ep

        raw_policies = data.get("policies_by_org")
        if not isinstance(raw_policies, Mapping):
            raise TypeError("Invalid sync state field: policies_by_org")
        policies_by_org: dict[str, dict[str, Any]] = {}
        for org, pol in raw_policies.items():
            if not isinstance(org, str) or not org or not isinstance(pol, Mapping):
                raise ValueError("Invalid entry in policies_by_org")
            policies_by_org[org] = dict(pol)

        last_bundle_sha384 = data.get("last_bundle_sha384")
        if last_bundle_sha384 is not None and not isinstance(last_bundle_sha384, str):
            raise ValueError("Invalid sync state field: last_bundle_sha384")

        last_bundle_id = data.get("last_bundle_id")
        if last_bundle_id is not None and not isinstance(last_bundle_id, str):
            raise ValueError("Invalid sync state field: last_bundle_id")

        synced_at = data.get("synced_at")
        if synced_at is not None and not isinstance(synced_at, str):
            raise ValueError("Invalid sync state field: synced_at")

        return cls(
            schema_version=schema_version,
            last_epoch_by_org=last_epoch_by_org,
            max_epoch=max_epoch,
            revoked_key_ids=tuple(sorted(set(revoked_list))),
            key_epochs=key_epochs,
            policies_by_org=policies_by_org,
            last_bundle_sha384=last_bundle_sha384,
            last_bundle_id=last_bundle_id,
            synced_at=synced_at,
        )


def _empty_sync_state() -> AirGapSyncState:
    return AirGapSyncState(
        schema_version=AIRGAP_STATE_SCHEMA_VERSION,
        last_epoch_by_org={},
        max_epoch=0,
        revoked_key_ids=(),
        key_epochs={},
        policies_by_org={},
        last_bundle_sha384=None,
        last_bundle_id=None,
        synced_at=None,
    )


@dataclass(frozen=True)
class AirGapSyncResult:
    """Structured result of air-gapped policy bundle verification or sync."""

    ok: bool
    error_code: str | None = None
    detail: str | None = None
    org_id: str | None = None
    bundle_id: str | None = None
    epoch: int | None = None
    payload_sha384: str | None = None
    state_path: str | None = None
    revoked_count: int = 0
    synced_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "detail": self.detail,
            "org_id": self.org_id,
            "bundle_id": self.bundle_id,
            "epoch": self.epoch,
            "payload_sha384": self.payload_sha384,
            "state_path": self.state_path,
            "revoked_count": self.revoked_count,
            "synced_at": self.synced_at,
        }


def build_airgap_policy_bundle(
    *,
    org_id: str,
    epoch: int,
    krl: Mapping[str, Any],
    policy: Mapping[str, Any] | None = None,
    keypair: KeyPair,
    bundle_id: str | None = None,
    generated_at: str | None = None,
    expires_at: str | None = None,
    alg: str | None = None,
    pqc_strict: bool = True,
    deterministic: bool = False,
) -> AirGapPolicyBundle:
    """Build and PQC-sign an offline :class:`AirGapPolicyBundle`."""
    if not isinstance(org_id, str) or not org_id.strip():
        raise ValueError("org_id must be a non-empty string")
    if not _is_strict_int(epoch) or epoch < 1:
        raise ValueError("epoch must be an integer >= 1")

    validated_krl = _validate_krl_mapping(krl)
    policy_dict = dict(policy) if policy is not None else {}
    resolved_generated_at = generated_at or _utc_now_iso()
    resolved_bundle_id = bundle_id or f"bundle-{org_id}-e{epoch}-{uuid.uuid4().hex[:12]}"

    body = _build_body_dict(
        schema_version=AIRGAP_BUNDLE_SCHEMA_VERSION,
        org_id=org_id,
        bundle_id=resolved_bundle_id,
        epoch=epoch,
        generated_at=resolved_generated_at,
        expires_at=expires_at,
        policy=policy_dict,
        krl=validated_krl,
    )
    canonical_body = _canonical_json_bytes(body)
    payload_sha384 = hash_bytes(canonical_body, alg="sha384")

    sign_alg = alg if alg is not None else (keypair.alg or DEFAULT_PQC_ALG)
    envelope: SignatureEnvelopeV2 = sign_envelope(
        canonical_body,
        keypair,
        alg=sign_alg,
        pqc_strict=pqc_strict,
        created_utc=resolved_generated_at,
        deterministic=deterministic,
    )

    return AirGapPolicyBundle(
        schema_version=AIRGAP_BUNDLE_SCHEMA_VERSION,
        org_id=org_id,
        bundle_id=resolved_bundle_id,
        epoch=epoch,
        generated_at=resolved_generated_at,
        expires_at=expires_at,
        policy=policy_dict,
        krl=validated_krl,
        payload_sha384=payload_sha384,
        signature_envelope=envelope.to_dict(),
    )


def load_airgap_sync_state(state_path: Path | str) -> AirGapSyncState:
    """Load persisted :class:`AirGapSyncState`, or return empty state if missing."""
    target = Path(state_path)
    if not target.exists():
        return _empty_sync_state()
    raw = target.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    return AirGapSyncState.from_dict(parsed)


def _parse_bundle_source(
    bundle_source: AirGapPolicyBundle | Mapping[str, Any] | str | bytes | Path,
) -> AirGapPolicyBundle:
    if isinstance(bundle_source, AirGapPolicyBundle):
        return bundle_source
    if isinstance(bundle_source, Mapping):
        return AirGapPolicyBundle.from_dict(bundle_source)
    if isinstance(bundle_source, Path):
        return AirGapPolicyBundle.from_json(bundle_source.read_text(encoding="utf-8"))
    if isinstance(bundle_source, (bytes, bytearray)):
        return AirGapPolicyBundle.from_json(bytes(bundle_source))
    if isinstance(bundle_source, str):
        stripped = bundle_source.lstrip()
        if not stripped.startswith("{"):
            candidate = Path(bundle_source)
            if candidate.is_file():
                return AirGapPolicyBundle.from_json(candidate.read_text(encoding="utf-8"))
        return AirGapPolicyBundle.from_json(bundle_source)
    raise TypeError(f"Unsupported bundle_source type: {type(bundle_source).__name__}")


def _fail_result(
    error_code: str,
    detail: str,
    *,
    bundle: AirGapPolicyBundle | None = None,
    state_path: str | None = None,
) -> AirGapSyncResult:
    return AirGapSyncResult(
        ok=False,
        error_code=error_code,
        detail=detail,
        org_id=bundle.org_id if bundle is not None else None,
        bundle_id=bundle.bundle_id if bundle is not None else None,
        epoch=bundle.epoch if bundle is not None else None,
        payload_sha384=bundle.payload_sha384 if bundle is not None else None,
        state_path=state_path,
        revoked_count=0,
        synced_at=None,
    )


def verify_airgap_policy_bundle(
    bundle_source: AirGapPolicyBundle | Mapping[str, Any] | str | bytes | Path,
    public_key: bytes,
    *,
    pqc_strict: bool = True,
    current_state: AirGapSyncState | None = None,
    state_path: Path | str | None = None,
    expected_org_id: str | None = None,
    now: datetime | str | None = None,
) -> tuple[AirGapPolicyBundle | None, AirGapSyncResult]:
    """Verify an air-gapped policy bundle fail-closed without mutating disk state."""
    state_path_str = str(state_path) if state_path is not None else None

    try:
        bundle = _parse_bundle_source(bundle_source)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return None, _fail_result(ERR_MALFORMED_BUNDLE, str(exc), state_path=state_path_str)

    if not _is_strict_int(bundle.epoch) or bundle.epoch < 1:
        return None, _fail_result(
            ERR_MALFORMED_BUNDLE,
            "bundle epoch must be an integer >= 1",
            bundle=bundle,
            state_path=state_path_str,
        )

    if expected_org_id is not None and bundle.org_id != expected_org_id:
        return None, _fail_result(
            ERR_MALFORMED_BUNDLE,
            f"Bundle org_id {bundle.org_id!r} does not match expected {expected_org_id!r}",
            bundle=bundle,
            state_path=state_path_str,
        )

    try:
        current_dt = _coerce_now(now)
    except (TypeError, ValueError) as exc:
        return None, _fail_result(
            ERR_MALFORMED_BUNDLE,
            f"Invalid 'now' timestamp: {exc}",
            bundle=bundle,
            state_path=state_path_str,
        )

    if bundle.expires_at is not None:
        try:
            exp_dt = _parse_utc_iso(bundle.expires_at)
        except ValueError as exc:
            return None, _fail_result(
                ERR_MALFORMED_BUNDLE,
                f"Invalid expires_at timestamp: {exc}",
                bundle=bundle,
                state_path=state_path_str,
            )
        if current_dt > exp_dt:
            return None, _fail_result(
                ERR_SIGNATURE_INVALID,
                "Bundle has expired",
                bundle=bundle,
                state_path=state_path_str,
            )

    canonical_body = bundle.canonical_body_bytes()

    # Check algorithm policy BEFORE digest mismatch so legacy ed25519 bundles
    # always fail with DEPRECATED_ALG_BLOCKED under pqc_strict=True.
    raw_alg = bundle.signature_envelope.get("alg")
    if pqc_strict and isinstance(raw_alg, str) and raw_alg.strip().lower() in DEPRECATED_ALGS:
        vr_alg = verify_envelope(
            bundle.signature_envelope,
            public_key,
            payload=None,
            pqc_strict=pqc_strict,
        )
        return None, _fail_result(
            vr_alg.error_code or ERR_DEPRECATED_ALG_BLOCKED,
            vr_alg.detail or f"Deprecated algorithm {raw_alg!r} is blocked",
            bundle=bundle,
            state_path=state_path_str,
        )

    digest_res = verify_digest(canonical_body, bundle.payload_sha384, alg="sha384")
    if not digest_res.ok:
        return None, _fail_result(
            ERR_SIGNATURE_INVALID,
            "SHA-384 digest mismatch",
            bundle=bundle,
            state_path=state_path_str,
        )

    vr = verify_envelope(
        bundle.signature_envelope,
        public_key,
        payload=canonical_body,
        pqc_strict=pqc_strict,
    )
    if not vr.ok:
        error_code = vr.error_code or ERR_SIGNATURE_INVALID
        if error_code == ERR_MALFORMED_ENVELOPE:
            error_code = ERR_MALFORMED_BUNDLE
        return None, _fail_result(
            error_code,
            vr.detail or "Signature verification failed",
            bundle=bundle,
            state_path=state_path_str,
        )

    state = current_state
    if state is None and state_path is not None:
        try:
            state = load_airgap_sync_state(state_path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            return None, _fail_result(
                ERR_MALFORMED_BUNDLE,
                f"Corrupt sync state: {exc}",
                bundle=bundle,
                state_path=state_path_str,
            )

    if state is not None:
        prev_epoch = state.last_epoch_by_org.get(bundle.org_id, 0)
        if bundle.epoch <= prev_epoch:
            return None, _fail_result(
                ERR_KRL_ROLLBACK_BLOCKED,
                (
                    f"Rollback blocked for org {bundle.org_id!r}: "
                    f"bundle epoch {bundle.epoch} <= last synced epoch {prev_epoch}"
                ),
                bundle=bundle,
                state_path=state_path_str,
            )

    revoked_entries = bundle.krl.get("revoked_key_ids", [])
    revoked_count = len(set(revoked_entries)) if isinstance(revoked_entries, (list, tuple, set)) else 0
    return bundle, AirGapSyncResult(
        ok=True,
        error_code=None,
        detail=None,
        org_id=bundle.org_id,
        bundle_id=bundle.bundle_id,
        epoch=bundle.epoch,
        payload_sha384=bundle.payload_sha384,
        state_path=state_path_str,
        revoked_count=revoked_count,
        synced_at=None,
    )


def sync_airgap_policy_bundle(
    bundle_source: AirGapPolicyBundle | Mapping[str, Any] | str | bytes | Path,
    public_key: bytes,
    *,
    state_path: Path | str,
    pqc_strict: bool = True,
    expected_org_id: str | None = None,
    now: datetime | str | None = None,
) -> AirGapSyncResult:
    """Verify and atomically apply an air-gapped policy & KRL bundle to ``state_path``."""
    target = Path(state_path)
    state_path_str = str(target)

    try:
        state = load_airgap_sync_state(target)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return _fail_result(
            ERR_MALFORMED_BUNDLE,
            f"Corrupt sync state: {exc}",
            state_path=state_path_str,
        )

    bundle, verify_res = verify_airgap_policy_bundle(
        bundle_source,
        public_key,
        pqc_strict=pqc_strict,
        current_state=state,
        expected_org_id=expected_org_id,
        now=now,
    )
    if not verify_res.ok or bundle is None:
        return AirGapSyncResult(
            ok=False,
            error_code=verify_res.error_code,
            detail=verify_res.detail,
            org_id=verify_res.org_id,
            bundle_id=verify_res.bundle_id,
            epoch=verify_res.epoch,
            payload_sha384=verify_res.payload_sha384,
            state_path=state_path_str,
            revoked_count=0,
            synced_at=None,
        )

    synced_at = _coerce_now(now).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_revoked_raw = bundle.krl.get("revoked_key_ids", [])
    merged_revoked = tuple(sorted(set(state.revoked_key_ids) | set(new_revoked_raw)))

    merged_key_epochs = dict(state.key_epochs)
    new_key_epochs = bundle.krl.get("key_epochs", {})
    if isinstance(new_key_epochs, Mapping):
        merged_key_epochs.update(new_key_epochs)

    new_last_epoch_by_org = dict(state.last_epoch_by_org)
    new_last_epoch_by_org[bundle.org_id] = bundle.epoch

    new_policies_by_org = {k: dict(v) for k, v in state.policies_by_org.items()}
    new_policies_by_org[bundle.org_id] = dict(bundle.policy)

    new_state = AirGapSyncState(
        schema_version=AIRGAP_STATE_SCHEMA_VERSION,
        last_epoch_by_org=new_last_epoch_by_org,
        max_epoch=max(state.max_epoch, bundle.epoch),
        revoked_key_ids=merged_revoked,
        key_epochs=merged_key_epochs,
        policies_by_org=new_policies_by_org,
        last_bundle_sha384=bundle.payload_sha384,
        last_bundle_id=bundle.bundle_id,
        synced_at=synced_at,
    )

    atomic_write_json(target, new_state.to_dict())

    return AirGapSyncResult(
        ok=True,
        error_code=None,
        detail=None,
        org_id=bundle.org_id,
        bundle_id=bundle.bundle_id,
        epoch=bundle.epoch,
        payload_sha384=bundle.payload_sha384,
        state_path=state_path_str,
        revoked_count=len(merged_revoked),
        synced_at=synced_at,
    )


def load_synced_krl_snapshot_dict(state_path: Path | str) -> dict[str, Any]:
    """Return a KRL snapshot dict derived from the persisted air-gap sync state."""
    state = load_airgap_sync_state(state_path)
    return {
        "schema_version": state.schema_version,
        "generated_at": state.synced_at,
        "revoked_key_ids": sorted(state.revoked_key_ids),
        "key_epochs": dict(state.key_epochs),
        "epoch": state.max_epoch,
        "airgap_bundle_sha384": state.last_bundle_sha384,
    }
