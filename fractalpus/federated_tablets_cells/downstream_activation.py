"""Fail-closed <50ms zero-trust downstream activation gate for cartridges, tablets, and capsules."""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.federated_tablets_cells.bundle_and_registry import FederatedBundle
from fractalpus.federated_tablets_cells.capsule_export_ops import (
    verify_bundle_merkle_inclusion,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _BUNDLE_ID_RE,
    _HEX64_RE,
    IntegrityError,
    _parse_iso_utc,
    _signature_message_bytes,
    _utc_now_iso,
    canonical_json_bytes,
)


@dataclass(frozen=True)
class DownstreamActivationReceipt:
    """Fail-closed receipt emitted by ``verify_downstream_activation_gate``."""

    allowed: bool
    artifact_kind: str
    artifact_id: str
    latency_ms: float
    within_50ms_budget: bool
    signature_valid: bool | None
    merkle_valid: bool | None
    privacy_clean: bool
    witness_replay_ok: bool | None
    violations: tuple[dict[str, str], ...] = ()
    verified_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "artifact_kind": str(self.artifact_kind),
            "artifact_id": str(self.artifact_id),
            "latency_ms": float(self.latency_ms),
            "within_50ms_budget": bool(self.within_50ms_budget),
            "signature_valid": self.signature_valid,
            "merkle_valid": self.merkle_valid,
            "privacy_clean": bool(self.privacy_clean),
            "witness_replay_ok": self.witness_replay_ok,
            "violations": [dict(v) for v in self.violations],
            "verified_utc": str(self.verified_utc),
        }


def _detect_artifact_kind(obj: Any, raw: Mapping[str, Any]) -> str:
    cls_name = type(obj).__name__
    if cls_name == "CartridgeV1":
        return "cartridge"
    if isinstance(obj, FederatedBundle):
        return "federated_tablet"
    if cls_name in ("ProofCarryingCapsule", "ProofCarryingCapsuleV1"):
        return "proof_capsule"

    if (
        "cartridge_id" in raw
        or ("overlays" in raw and "squads" in raw)
        or "bundle_sha256" in raw
        or "domain_name" in raw
    ):
        return "cartridge"
    if (
        "artifact_type" in raw
        and "publisher_id" in raw
        and "bundle_id" in raw
        and "payload" in raw
    ):
        return "federated_tablet"
    if "capsule_id" in raw and (
        "primitives" in raw
        or "primitive" in raw
        or "proof_certificate" in raw
        or "golden_vectors" in raw
        or "schema_version" in raw
        or "merkle_root" in raw
        or "merkle_bundle" in raw
        or "leaves" in raw
        or "merkle_proofs" in raw
    ):
        return "proof_capsule"
    return "unknown"


def _verify_detached_signature_any_keyring(
    *,
    keyring: Any,
    signature: Mapping[str, Any],
    payload_bytes: bytes,
    bundle: FederatedBundle | None = None,
) -> bool:
    if keyring is None:
        return False
    if bundle is not None:
        verify_bundle_fn = getattr(keyring, "verify_bundle", None)
        if callable(verify_bundle_fn):
            try:
                return bool(verify_bundle_fn(bundle))
            except Exception:
                return False
        verify_sig_fn = getattr(keyring, "verify_signature", None)
        if callable(verify_sig_fn):
            try:
                return bool(verify_sig_fn(bundle))
            except Exception:
                return False

    verify_fn = getattr(keyring, "verify", None)
    if callable(verify_fn):
        alg = str(signature.get("algorithm", ""))
        key_id = str(signature.get("key_id", ""))
        sig_hex = str(signature.get("sig_hex") or signature.get("digest") or "")
        if not alg or not key_id or not sig_hex:
            return False
        try:
            return bool(verify_fn(alg, key_id, payload_bytes, sig_hex))
        except Exception:
            return False
    return False


def _replay_ast_witnesses_bounded(
    witnesses: Any,
    *,
    max_replay_steps: int,
    max_latency_ms: float,
) -> tuple[bool, list[dict[str, str]]]:
    """Run bounded AST witness replay if witnesses are present; fail closed on any error."""
    if not isinstance(witnesses, Sequence) or isinstance(witnesses, (str, bytes)):
        return False, [
            {
                "code": "invalid_ast_witnesses",
                "path": "$.ast_witnesses",
                "detail": "ast_witnesses must be a sequence of witness mappings.",
            }
        ]
    try:
        from fractalpus.proof_carrying_capsules import _eval_ast_sandboxed
    except Exception as exc:
        return False, [
            {
                "code": "witness_replay_unavailable",
                "path": "$.ast_witnesses",
                "detail": f"Bounded AST replay sandbox unavailable: {exc}",
            }
        ]

    deadline_ns = time.perf_counter_ns() + int(max(1.0, float(max_latency_ms)) * 1_000_000)
    violations: list[dict[str, str]] = []
    for idx, item in enumerate(witnesses):
        if not isinstance(item, Mapping):
            violations.append(
                {
                    "code": "invalid_ast_witness",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": "AST witness entry must be a mapping.",
                }
            )
            continue
        body = item.get("body") or item.get("ast")
        env = item.get("env") or item.get("inputs") or {}
        if not isinstance(body, Mapping) or not isinstance(env, Mapping):
            violations.append(
                {
                    "code": "invalid_ast_witness",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": "AST witness must provide mapping 'body' and 'env'.",
                }
            )
            continue
        expected = item.get("expected")
        raw_tol = item.get("tol", 1e-6)
        if isinstance(raw_tol, bool) or not isinstance(raw_tol, (int, float)):
            violations.append(
                {
                    "code": "invalid_witness_tolerance",
                    "path": f"$.ast_witnesses[{idx}].tol",
                    "detail": "AST witness tolerance must be a finite non-negative number.",
                }
            )
            continue
        tol = float(raw_tol)
        if not math.isfinite(tol) or tol < 0.0:
            violations.append(
                {
                    "code": "invalid_witness_tolerance",
                    "path": f"$.ast_witnesses[{idx}].tol",
                    "detail": "AST witness tolerance must be a finite non-negative number.",
                }
            )
            continue
        try:
            clean_env: dict[str, float] = {}
            for k, v in env.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"env[{k!r}] must be numeric")
                fv = float(v)
                if not math.isfinite(fv):
                    raise ValueError(f"env[{k!r}] must be finite")
                clean_env[str(k)] = fv
            actual = _eval_ast_sandboxed(
                dict(body),
                clean_env,
                max_steps=max_replay_steps,
                deadline_ns=deadline_ns,
            )
        except Exception as exc:
            violations.append(
                {
                    "code": "witness_replay_failed",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": f"AST witness replay failed: {exc}",
                }
            )
            continue
        if not math.isfinite(float(actual)):
            violations.append(
                {
                    "code": "witness_replay_non_finite",
                    "path": f"$.ast_witnesses[{idx}]",
                    "detail": "AST witness replay produced a non-finite output.",
                }
            )
            continue
        if expected is not None:
            if isinstance(expected, bool) or not isinstance(expected, (int, float)):
                violations.append(
                    {
                        "code": "invalid_witness_expected",
                        "path": f"$.ast_witnesses[{idx}].expected",
                        "detail": "AST witness expected value must be a finite number.",
                    }
                )
                continue
            expected_f = float(expected)
            if not math.isfinite(expected_f):
                violations.append(
                    {
                        "code": "invalid_witness_expected",
                        "path": f"$.ast_witnesses[{idx}].expected",
                        "detail": "AST witness expected value must be a finite number.",
                    }
                )
                continue
            if abs(float(actual) - expected_f) > tol:
                violations.append(
                    {
                        "code": "witness_replay_mismatch",
                        "path": f"$.ast_witnesses[{idx}]",
                        "detail": "AST witness replay output did not match expected value.",
                    }
                )
    return (len(violations) == 0), violations


def verify_downstream_activation_gate(
    artifact_or_path: Any,
    *,
    keyring: Any = None,
    trust_policy: Any = None,
    require_signature: bool = False,
    require_merkle_proof: bool = False,
    merkle_proof: Any = None,
    expected_merkle_root: str | None = None,
    enforce_latency_budget: bool = True,
    max_latency_ms: float = 50.0,
    max_replay_steps: int = 250,
    now_utc: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> DownstreamActivationReceipt:
    """Fail-closed <50ms zero-trust downstream activation gate for cartridges, tablets, and capsules."""
    start_ns = time.perf_counter_ns()
    violations: list[dict[str, str]] = []
    if now_utc is not None:
        try:
            _parse_iso_utc(now_utc, "now_utc")
            verified_ts = now_utc
        except IntegrityError as exc:
            verified_ts = _utc_now_iso()
            violations.append(
                {
                    "code": "invalid_now_utc",
                    "path": "$.now_utc",
                    "detail": str(exc),
                }
            )
    else:
        verified_ts = _utc_now_iso()

    trusted_key_ids: tuple[str, ...] = tuple(
        str(k) for k in (getattr(trust_policy, "trusted_key_ids", ()) or ())
    )
    revoked_key_ids: tuple[str, ...] = tuple(
        str(k) for k in (getattr(trust_policy, "revoked_key_ids", ()) or ())
    )
    effective_require_signature = bool(
        require_signature or getattr(trust_policy, "require_signature", False)
    )

    def _finalize(
        *,
        allowed: bool,
        artifact_kind: str,
        artifact_id: str,
        signature_valid: bool | None,
        merkle_valid: bool | None,
        privacy_clean: bool,
        witness_replay_ok: bool | None,
    ) -> DownstreamActivationReceipt:
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        within_budget = elapsed_ms < float(max_latency_ms)
        final_allowed = bool(allowed) and len(violations) == 0 and bool(privacy_clean)
        if enforce_latency_budget and not within_budget:
            violations.append(
                {
                    "code": "latency_budget_exceeded",
                    "path": "$",
                    "detail": (
                        f"Verification latency {elapsed_ms:.2f}ms exceeded "
                        f"budget {float(max_latency_ms):.2f}ms."
                    ),
                }
            )
            final_allowed = False
        return DownstreamActivationReceipt(
            allowed=final_allowed,
            artifact_kind=artifact_kind,
            artifact_id=artifact_id,
            latency_ms=elapsed_ms,
            within_50ms_budget=within_budget,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=bool(privacy_clean),
            witness_replay_ok=witness_replay_ok,
            violations=tuple(violations),
            verified_utc=verified_ts,
        )

    # 1. Load & validate input shape fail-closed
    raw: dict[str, Any]
    if isinstance(artifact_or_path, (Path, str)):
        path = Path(artifact_or_path)
        if path.is_symlink():
            violations.append(
                {
                    "code": "symlink_rejected",
                    "path": str(path),
                    "detail": "Refusing to verify symlinked artifact file.",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            violations.append(
                {
                    "code": "unreadable_file",
                    "path": str(path),
                    "detail": f"Failed to read artifact file: {exc}",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            violations.append(
                {
                    "code": "invalid_json",
                    "path": str(path),
                    "detail": f"Invalid JSON in artifact file: {exc}",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        if not isinstance(parsed, Mapping):
            violations.append(
                {
                    "code": "invalid_top_level_type",
                    "path": "$",
                    "detail": f"Expected JSON object, got {type(parsed).__name__}.",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
        raw = dict(parsed)
    elif isinstance(artifact_or_path, FederatedBundle):
        raw = artifact_or_path.to_dict()
    elif isinstance(artifact_or_path, Mapping):
        raw = dict(artifact_or_path)
    elif hasattr(artifact_or_path, "to_dict") and callable(artifact_or_path.to_dict):
        try:
            converted = artifact_or_path.to_dict()
            if not isinstance(converted, Mapping):
                raise TypeError("to_dict() did not return a mapping")
            raw = dict(converted)
        except Exception as exc:
            violations.append(
                {
                    "code": "invalid_artifact_object",
                    "path": "$",
                    "detail": f"Failed to serialize artifact object: {exc}",
                }
            )
            return _finalize(
                allowed=False,
                artifact_kind="unknown",
                artifact_id="",
                signature_valid=None,
                merkle_valid=None,
                privacy_clean=False,
                witness_replay_ok=None,
            )
    else:
        violations.append(
            {
                "code": "unsupported_artifact_type",
                "path": "$",
                "detail": f"Unsupported artifact type: {type(artifact_or_path).__name__}.",
            }
        )
        return _finalize(
            allowed=False,
            artifact_kind="unknown",
            artifact_id="",
            signature_valid=None,
            merkle_valid=None,
            privacy_clean=False,
            witness_replay_ok=None,
        )

    artifact_kind = _detect_artifact_kind(artifact_or_path, raw)
    if artifact_kind == "unknown":
        violations.append(
            {
                "code": "unknown_artifact_kind",
                "path": "$",
                "detail": "Artifact does not match cartridge, federated_tablet, or proof_capsule schema.",
            }
        )
        return _finalize(
            allowed=False,
            artifact_kind="unknown",
            artifact_id="",
            signature_valid=None,
            merkle_valid=None,
            privacy_clean=False,
            witness_replay_ok=None,
        )

    # 2. Hard Privacy Rail leak scan (always enforced across all artifact kinds)
    hygiene_findings = scan_bundle_hygiene(raw)
    privacy_clean = len(hygiene_findings) == 0
    for finding in hygiene_findings:
        violations.append(
            {
                "code": finding.code,
                "path": finding.field_path,
                "detail": finding.detail,
            }
        )

    signature_valid: bool | None = None
    merkle_valid: bool | None = None
    witness_replay_ok: bool | None = None
    artifact_id = ""

    if artifact_kind == "cartridge":
        artifact_id = str(raw.get("cartridge_id") or raw.get("name") or "")
        try:
            from fractalpus.cartridges import verify_cartridge

            sig = inspect.signature(verify_cartridge)
            supported = set(sig.parameters.keys())
            candidate_kwargs: dict[str, Any] = {
                "config": config,
                "keyring": keyring,
                "require_signature": effective_require_signature,
                "require_merkle_proof": require_merkle_proof,
                "merkle_proof": merkle_proof,
                "expected_merkle_root": expected_merkle_root,
                "max_verification_ms": max_latency_ms,
                "max_replay_steps": max_replay_steps,
                "trusted_key_ids": trusted_key_ids,
                "revoked_key_ids": revoked_key_ids,
            }
            call_kwargs = {k: v for k, v in candidate_kwargs.items() if k in supported}
            res = verify_cartridge(raw, **call_kwargs)
            for v in getattr(res, "violations", ()):
                violations.append(
                    {
                        "code": str(getattr(v, "code", "cartridge_violation")),
                        "path": str(getattr(v, "path", "$")),
                        "detail": str(getattr(v, "detail", "")),
                    }
                )
            signature_valid = getattr(res, "signature_valid", None)
            merkle_valid = getattr(res, "merkle_valid", None)
            witness_replay_ok = getattr(res, "witness_replay_ok", None)
            if getattr(res, "privacy_clean", True) is False:
                privacy_clean = False
        except Exception as exc:
            violations.append(
                {
                    "code": "cartridge_verifier_error",
                    "path": "$",
                    "detail": f"Cartridge verifier failed: {exc}",
                }
            )

        # Fallback signature check if verify_cartridge did not evaluate signatures
        raw_sig = raw.get("signature")
        if signature_valid is None and (effective_require_signature or isinstance(raw_sig, Mapping)):
            if not isinstance(raw_sig, Mapping):
                signature_valid = False
                violations.append(
                    {
                        "code": "missing_signature",
                        "path": "$.signature",
                        "detail": "Cartridge signature is required but missing.",
                    }
                )
            else:
                key_id = str(raw_sig.get("key_id", ""))
                if key_id in revoked_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "key_revoked",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {key_id!r} is revoked.",
                        }
                    )
                elif trusted_key_ids and key_id not in trusted_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "untrusted_key",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {key_id!r} is not in trusted_key_ids.",
                        }
                    )
                else:
                    unsigned_cart = {k: v for k, v in raw.items() if k != "signature"}
                    ok_sig = _verify_detached_signature_any_keyring(
                        keyring=keyring,
                        signature=raw_sig,
                        payload_bytes=canonical_json_bytes(unsigned_cart),
                    )
                    signature_valid = ok_sig
                    if not ok_sig:
                        violations.append(
                            {
                                "code": "invalid_signature",
                                "path": "$.signature",
                                "detail": "Cartridge signature verification failed.",
                            }
                        )

        # Fallback Merkle check if verify_cartridge did not evaluate Merkle proof
        effective_proof = merkle_proof if merkle_proof is not None else raw.get("merkle_proof")
        if merkle_valid is None:
            if effective_proof is not None:
                merkle_ok = verify_bundle_merkle_inclusion(
                    raw,
                    effective_proof,
                    expected_root=expected_merkle_root,
                )
                merkle_valid = merkle_ok
                if not merkle_ok:
                    violations.append(
                        {
                            "code": "merkle_inclusion_failed",
                            "path": "$.merkle_proof",
                            "detail": "RFC 6962 Merkle inclusion proof verification failed.",
                        }
                    )
            elif require_merkle_proof:
                merkle_valid = False
                violations.append(
                    {
                        "code": "missing_merkle_proof",
                        "path": "$.merkle_proof",
                        "detail": "Merkle inclusion proof is required but missing.",
                    }
                )

        # Fallback bounded AST witness replay if present and not already checked
        if witness_replay_ok is None and "ast_witnesses" in raw and raw["ast_witnesses"] is not None:
            witness_replay_ok, w_violations = _replay_ast_witnesses_bounded(
                raw["ast_witnesses"],
                max_replay_steps=max_replay_steps,
                max_latency_ms=max_latency_ms,
            )
            violations.extend(w_violations)

        return _finalize(
            allowed=len(violations) == 0,
            artifact_kind="cartridge",
            artifact_id=artifact_id,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            witness_replay_ok=witness_replay_ok,
        )

    if artifact_kind == "federated_tablet":
        artifact_id = str(raw.get("bundle_id") or "")
        bundle_obj: FederatedBundle | None = None
        try:
            bundle_obj = (
                artifact_or_path
                if isinstance(artifact_or_path, FederatedBundle)
                else FederatedBundle.from_dict(raw)
            )
            artifact_id = bundle_obj.bundle_id
            verify_bundle_integrity(bundle_obj, keyring=None, require_signature=False)
        except IntegrityError as exc:
            violations.append(
                {
                    "code": "integrity_error",
                    "path": "$",
                    "detail": str(exc),
                }
            )

        # Signature verification
        sig_dict = bundle_obj.signature if bundle_obj is not None else raw.get("signature")
        if not isinstance(sig_dict, Mapping):
            if effective_require_signature:
                signature_valid = False
                violations.append(
                    {
                        "code": "missing_signature",
                        "path": "$.signature",
                        "detail": "Bundle signature is required but missing.",
                    }
                )
        else:
            key_id = str(sig_dict.get("key_id", ""))
            if key_id in revoked_key_ids:
                signature_valid = False
                violations.append(
                    {
                        "code": "key_revoked",
                        "path": "$.signature.key_id",
                        "detail": f"Signing key {key_id!r} is revoked.",
                    }
                )
            elif trusted_key_ids and key_id not in trusted_key_ids:
                signature_valid = False
                violations.append(
                    {
                        "code": "untrusted_key",
                        "path": "$.signature.key_id",
                        "detail": f"Signing key {key_id!r} is not in trusted_key_ids.",
                    }
                )
            elif bundle_obj is not None:
                ok_sig = _verify_detached_signature_any_keyring(
                    keyring=keyring,
                    signature=sig_dict,
                    payload_bytes=_signature_message_bytes(bundle_obj),
                    bundle=bundle_obj,
                )
                signature_valid = ok_sig
                if not ok_sig:
                    violations.append(
                        {
                            "code": "invalid_signature",
                            "path": "$.signature",
                            "detail": "Bundle signature verification failed.",
                        }
                    )
            else:
                signature_valid = False

        # Merkle inclusion proof verification
        remote_claims = raw.get("remote_claims") if isinstance(raw.get("remote_claims"), Mapping) else {}
        effective_proof = (
            merkle_proof
            if merkle_proof is not None
            else (raw.get("merkle_proof") or remote_claims.get("merkle_proof"))
        )
        if effective_proof is not None:
            target_bundle: Any = bundle_obj if bundle_obj is not None else raw
            merkle_ok = verify_bundle_merkle_inclusion(
                target_bundle,
                effective_proof,
                expected_root=expected_merkle_root,
            )
            merkle_valid = merkle_ok
            if not merkle_ok:
                violations.append(
                    {
                        "code": "merkle_inclusion_failed",
                        "path": "$.merkle_proof",
                        "detail": "RFC 6962 Merkle inclusion proof verification failed.",
                    }
                )
        elif require_merkle_proof:
            merkle_valid = False
            violations.append(
                {
                    "code": "missing_merkle_proof",
                    "path": "$.merkle_proof",
                    "detail": "Merkle inclusion proof is required but missing.",
                }
            )

        # Bounded AST witness replay when present
        payload_map = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else {}
        ast_witnesses = raw.get("ast_witnesses")
        if ast_witnesses is None:
            ast_witnesses = payload_map.get("ast_witnesses")
        if ast_witnesses is not None:
            witness_replay_ok, w_violations = _replay_ast_witnesses_bounded(
                ast_witnesses,
                max_replay_steps=max_replay_steps,
                max_latency_ms=max_latency_ms,
            )
            violations.extend(w_violations)

        return _finalize(
            allowed=len(violations) == 0,
            artifact_kind="federated_tablet",
            artifact_id=artifact_id,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            witness_replay_ok=witness_replay_ok,
        )

    # artifact_kind == "proof_capsule"
    artifact_id = str(raw.get("capsule_id") or "")

    # ProofCarryingCapsuleV1 4-leaf Merkle release dict detection
    is_v1_merkle_capsule = (
        isinstance(raw, Mapping)
        and "capsule_id" in raw
        and any(k in raw for k in ("merkle_root", "merkle_bundle", "leaves", "merkle_proofs"))
        and "primitives" not in raw
        and "primitive" not in raw
    )
    if is_v1_merkle_capsule:
        # 1. Content-addressed capsule_id check
        capsule_id_raw = raw.get("capsule_id")
        body = {k: v for k, v in raw.items() if k not in ("capsule_id", "signature")}
        try:
            expected_capsule_id = f"sha256:{hashlib.sha256(canonical_json_bytes(body)).hexdigest()}"
        except Exception as exc:
            expected_capsule_id = ""
            violations.append(
                {
                    "code": "capsule_canonicalization_error",
                    "path": "$",
                    "detail": f"Failed to canonicalize ProofCarryingCapsuleV1 body: {exc}",
                }
            )
        if (
            not isinstance(capsule_id_raw, str)
            or not _BUNDLE_ID_RE.match(capsule_id_raw)
            or not expected_capsule_id
            or not hmac.compare_digest(capsule_id_raw, expected_capsule_id)
        ):
            violations.append(
                {
                    "code": "capsule_id_mismatch",
                    "path": "$.capsule_id",
                    "detail": "ProofCarryingCapsuleV1 capsule_id does not match canonical SHA-256 content hash.",
                }
            )

        # 2. Detached signature check
        raw_sig = raw.get("signature")
        if raw_sig is not None or effective_require_signature:
            if not isinstance(raw_sig, Mapping):
                signature_valid = False
                violations.append(
                    {
                        "code": "missing_signature",
                        "path": "$.signature",
                        "detail": "ProofCarryingCapsuleV1 signature is required and must be a mapping.",
                    }
                )
            else:
                sig_alg = raw_sig.get("algorithm")
                sig_key_id = raw_sig.get("key_id")
                sig_hex = raw_sig.get("sig_hex")
                if (
                    not isinstance(sig_alg, str)
                    or not sig_alg.strip()
                    or not isinstance(sig_key_id, str)
                    or not sig_key_id.strip()
                    or not isinstance(sig_hex, str)
                    or not sig_hex
                    or len(sig_hex) % 2 != 0
                    or not re.fullmatch(r"[0-9a-fA-F]+", sig_hex)
                ):
                    signature_valid = False
                    violations.append(
                        {
                            "code": "invalid_signature_format",
                            "path": "$.signature",
                            "detail": "Signature must include non-empty algorithm, key_id, and even-length hex sig_hex.",
                        }
                    )
                elif sig_key_id in revoked_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "key_revoked",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {sig_key_id!r} is revoked.",
                        }
                    )
                elif trusted_key_ids and sig_key_id not in trusted_key_ids:
                    signature_valid = False
                    violations.append(
                        {
                            "code": "untrusted_key",
                            "path": "$.signature.key_id",
                            "detail": f"Signing key {sig_key_id!r} is not in trusted_key_ids.",
                        }
                    )
                elif keyring is None or not callable(getattr(keyring, "verify", None)):
                    signature_valid = False
                    violations.append(
                        {
                            "code": "missing_keyring",
                            "path": "$.signature",
                            "detail": "Keyring with verify() is required to verify ProofCarryingCapsuleV1 signature.",
                        }
                    )
                else:
                    try:
                        signing_bytes = canonical_json_bytes({**body, "capsule_id": capsule_id_raw})
                        ok_sig = bool(keyring.verify(sig_alg, sig_key_id, signing_bytes, sig_hex))
                    except Exception:
                        ok_sig = False
                    signature_valid = ok_sig
                    if not ok_sig:
                        violations.append(
                            {
                                "code": "invalid_signature",
                                "path": "$.signature",
                                "detail": "ProofCarryingCapsuleV1 detached signature verification failed.",
                            }
                        )

        # 3. RFC 6962 Merkle verification
        merkle_ok = True
        try:
            from fractalpus.merkle_provenance import (
                InclusionProof,
                compute_merkle_root,
                hash_leaf,
                verify_inclusion_proof,
            )

            merkle_root_raw = raw.get("merkle_root")
            if not isinstance(merkle_root_raw, str) or not _HEX64_RE.match(merkle_root_raw.strip().lower()):
                merkle_ok = False
                violations.append(
                    {
                        "code": "invalid_merkle_root",
                        "path": "$.merkle_root",
                        "detail": "ProofCarryingCapsuleV1 merkle_root must be a 64-char hex string.",
                    }
                )
                merkle_root_norm = ""
            else:
                merkle_root_norm = merkle_root_raw.strip().lower()
                if expected_merkle_root is not None:
                    if (
                        not isinstance(expected_merkle_root, str)
                        or not expected_merkle_root.strip()
                        or not hmac.compare_digest(merkle_root_norm, expected_merkle_root.strip().lower())
                    ):
                        merkle_ok = False
                        violations.append(
                            {
                                "code": "merkle_root_mismatch",
                                "path": "$.merkle_root",
                                "detail": "ProofCarryingCapsuleV1 merkle_root does not match expected_merkle_root.",
                            }
                        )

            raw_merkle_bundle = raw.get("merkle_bundle")
            has_merkle_bundle = False
            if isinstance(raw_merkle_bundle, Mapping):
                has_merkle_bundle = True
                from fractalpus.merkle_provenance import verify_release_merkle_bundle

                bundle_ver = verify_release_merkle_bundle(raw_merkle_bundle)
                if not bundle_ver.valid:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_bundle_invalid",
                            "path": "$.merkle_bundle",
                            "detail": f"RFC 6962 Merkle bundle verification failed: {bundle_ver.reason}",
                        }
                    )
                raw_bundle_root = raw_merkle_bundle.get("merkle_root")
                bundle_root = raw_bundle_root.strip().lower() if isinstance(raw_bundle_root, str) else ""
                if merkle_root_norm and (
                    not bundle_root or not hmac.compare_digest(bundle_root, merkle_root_norm)
                ):
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_root_mismatch",
                            "path": "$.merkle_bundle.merkle_root",
                            "detail": "merkle_bundle.merkle_root does not match capsule merkle_root.",
                        }
                    )
            elif raw_merkle_bundle is not None:
                merkle_ok = False
                violations.append(
                    {
                        "code": "invalid_merkle_bundle",
                        "path": "$.merkle_bundle",
                        "detail": "ProofCarryingCapsuleV1 merkle_bundle must be a mapping.",
                    }
                )

            raw_proofs = raw.get("merkle_proofs")
            proof_entries: list[Any] = []
            if isinstance(raw_proofs, (list, tuple)):
                proof_entries.extend(raw_proofs)
            elif raw_proofs is not None:
                merkle_ok = False
                violations.append(
                    {
                        "code": "invalid_merkle_proofs",
                        "path": "$.merkle_proofs",
                        "detail": "ProofCarryingCapsuleV1 merkle_proofs must be a list or tuple.",
                    }
                )
            if merkle_proof is not None:
                proof_entries.append(merkle_proof)

            if not has_merkle_bundle and len(proof_entries) == 0:
                merkle_ok = False
                violations.append(
                    {
                        "code": "missing_merkle_proofs",
                        "path": "$.merkle_proofs",
                        "detail": "ProofCarryingCapsuleV1 requires at least one RFC 6962 inclusion proof.",
                    }
                )

            parsed_proofs: list[tuple[Any, InclusionProof]] = []
            for idx, entry in enumerate(proof_entries):
                try:
                    proof_obj = entry if isinstance(entry, InclusionProof) else InclusionProof.from_dict(entry)
                except Exception as exc:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "invalid_merkle_proof",
                            "path": f"$.merkle_proofs[{idx}]",
                            "detail": f"Failed to parse Merkle inclusion proof: {exc}",
                        }
                    )
                    continue
                if merkle_root_norm and not hmac.compare_digest(proof_obj.merkle_root.lower(), merkle_root_norm):
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_proof_root_mismatch",
                            "path": f"$.merkle_proofs[{idx}]",
                            "detail": "Inclusion proof merkle_root does not match capsule merkle_root.",
                        }
                    )
                ver = verify_inclusion_proof(proof_obj)
                if not ver.valid:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "merkle_inclusion_failed",
                            "path": f"$.merkle_proofs[{idx}]",
                            "detail": f"RFC 6962 Merkle inclusion proof failed: {ver.reason}",
                        }
                    )
                parsed_proofs.append((entry, proof_obj))

            if "leaves" in raw and raw["leaves"] is not None:
                leaves_raw = raw["leaves"]
                if not isinstance(leaves_raw, Mapping) or len(leaves_raw) == 0:
                    merkle_ok = False
                    violations.append(
                        {
                            "code": "invalid_leaves",
                            "path": "$.leaves",
                            "detail": "ProofCarryingCapsuleV1 leaves must be a non-empty mapping.",
                        }
                    )
                else:
                    def _leaf_candidates(k: str, v: Any) -> set[str]:
                        cands: set[str] = set()
                        if isinstance(v, str) and _HEX64_RE.match(v.strip().lower()):
                            cands.add(v.strip().lower())
                        if isinstance(v, Mapping):
                            cands.add(hash_leaf(dict(v)).lower())
                        cands.add(hash_leaf({k: v}).lower())
                        cands.add(hash_leaf({"name": k, "value": v}).lower())
                        cands.add(hash_leaf({"name": k, "payload": v}).lower())
                        return cands

                    leaf_cands_by_key: dict[str, set[str]] = {
                        str(k): _leaf_candidates(str(k), v) for k, v in leaves_raw.items()
                    }
                    # Verify named proofs against their corresponding leaf entry
                    for idx, (entry, proof_obj) in enumerate(parsed_proofs):
                        if isinstance(entry, Mapping):
                            leaf_key = entry.get("leaf_name") or entry.get("section") or entry.get("name")
                            if isinstance(leaf_key, str) and leaf_key in leaf_cands_by_key:
                                if proof_obj.leaf_hash.lower() not in leaf_cands_by_key[leaf_key]:
                                    merkle_ok = False
                                    violations.append(
                                        {
                                            "code": "merkle_leaf_hash_mismatch",
                                            "path": f"$.leaves.{leaf_key}",
                                            "detail": f"Recomputed leaf hash for {leaf_key!r} does not match inclusion proof.",
                                        }
                                    )
                    # Verify every leaf entry matches at least one verified proof leaf_hash
                    proof_leaf_hashes = {proof_obj.leaf_hash.lower() for _, proof_obj in parsed_proofs}
                    for k, cands in leaf_cands_by_key.items():
                        if not (cands & proof_leaf_hashes):
                            merkle_ok = False
                            violations.append(
                                {
                                    "code": "merkle_leaf_tampered",
                                    "path": f"$.leaves.{k}",
                                    "detail": f"Leaf {k!r} does not match any Merkle inclusion proof leaf_hash.",
                                }
                            )

            if parsed_proofs and merkle_root_norm:
                by_seq: dict[int, InclusionProof] = {}
                for _, proof_obj in parsed_proofs:
                    by_seq[proof_obj.seq] = proof_obj
                sorted_proofs = [by_seq[s] for s in sorted(by_seq.keys())]
                tree_size = sorted_proofs[0].tree_size
                if len(sorted_proofs) == tree_size and sorted(by_seq.keys()) == list(range(tree_size)):
                    recomputed_root = compute_merkle_root([p.leaf_hash for p in sorted_proofs]).lower()
                    if not hmac.compare_digest(recomputed_root, merkle_root_norm):
                        merkle_ok = False
                        violations.append(
                            {
                                "code": "merkle_root_recompute_mismatch",
                                "path": "$.merkle_root",
                                "detail": "Recomputed Merkle root from proofs does not match capsule merkle_root.",
                            }
                        )
        except Exception as exc:
            merkle_ok = False
            violations.append(
                {
                    "code": "merkle_verification_error",
                    "path": "$.merkle_proofs",
                    "detail": f"ProofCarryingCapsuleV1 Merkle verification failed: {exc}",
                }
            )

        merkle_valid = merkle_ok
        return _finalize(
            allowed=len(violations) == 0,
            artifact_kind="proof_capsule",
            artifact_id=artifact_id,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            witness_replay_ok=witness_replay_ok,
        )

    try:
        from fractalpus.proof_carrying_capsules import (
            CapsuleTrustPolicy,
            verify_and_import_capsule,
        )

        if isinstance(trust_policy, CapsuleTrustPolicy):
            effective_policy = trust_policy
        else:
            effective_policy = CapsuleTrustPolicy(
                trusted_key_ids=trusted_key_ids,
                revoked_key_ids=revoked_key_ids,
                require_signature=effective_require_signature,
                max_replay_steps=max_replay_steps,
                max_replay_budget_ms=float(max_latency_ms),
            )
        cap_receipt, _ = verify_and_import_capsule(
            raw,
            effective_policy,
            target_library=None,
            keyring=keyring,
            now_utc=verified_ts,
        )
        artifact_id = str(cap_receipt.capsule_id or artifact_id)
        if raw.get("signature") is not None or effective_policy.require_signature:
            signature_valid = bool(cap_receipt.signature_valid)
        else:
            signature_valid = None
        if not cap_receipt.leakage_clean:
            privacy_clean = False
        if cap_receipt.witness_total_count > 0:
            witness_replay_ok = (
                cap_receipt.witness_pass_count == cap_receipt.witness_total_count
            )
        elif cap_receipt.status == "ACCEPTED":
            witness_replay_ok = True
        else:
            witness_replay_ok = False
        if cap_receipt.status != "ACCEPTED":
            violations.append(
                {
                    "code": str(cap_receipt.reject_reason or "capsule_rejected"),
                    "path": "$",
                    "detail": f"Proof capsule rejected: {cap_receipt.reject_reason}",
                }
            )
    except Exception as exc:
        witness_replay_ok = False
        violations.append(
            {
                "code": "capsule_verifier_error",
                "path": "$",
                "detail": f"Proof capsule verification failed: {exc}",
            }
        )

    effective_proof = merkle_proof if merkle_proof is not None else raw.get("merkle_proof")
    if effective_proof is not None:
        merkle_ok = verify_bundle_merkle_inclusion(
            raw,
            effective_proof,
            expected_root=expected_merkle_root,
        )
        merkle_valid = merkle_ok
        if not merkle_ok:
            violations.append(
                {
                    "code": "merkle_inclusion_failed",
                    "path": "$.merkle_proof",
                    "detail": "RFC 6962 Merkle inclusion proof verification failed.",
                }
            )
    elif require_merkle_proof:
        merkle_valid = False
        violations.append(
            {
                "code": "missing_merkle_proof",
                "path": "$.merkle_proof",
                "detail": "Merkle inclusion proof is required but missing.",
            }
        )

    return _finalize(
        allowed=len(violations) == 0,
        artifact_kind="proof_capsule",
        artifact_id=artifact_id,
        signature_valid=signature_valid,
        merkle_valid=merkle_valid,
        privacy_clean=privacy_clean,
        witness_replay_ok=witness_replay_ok,
    )
