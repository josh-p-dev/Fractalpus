"""Proof-carrying capsules for zero-leakage, cryptographically signed primitive exchange.

Pure-stdlib, ``python -I`` compatible implementation of Contract B1:
- Canonical SHA-256 content addressing (``sha256:<hex>``)
- Detached HMAC-SHA256 signatures + extensible ``ed25519-envelope`` verifier hook
- Zero-leakage payload scanning via ``fractalpus.eval_firewall``
- Proof certificate verification via ``fractalpus.proof_verifier``
- Isolated pure-Python bounded AST replay sandbox for golden vectors
- Content-addressed ``CapsuleLedger`` with optional JSON/JSONL persistence
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import time
import warnings
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

from fractalpus import eval_firewall, proof_verifier
from fractalpus.library_compressor import (
    CompressedPrimitive,
    primitive_from_dict,
    primitive_to_dict,
)
from fractalpus.merkle_provenance import (
    ReleaseMerkleBundle,
    build_release_merkle_tree,
    scan_hard_privacy_rail,
    verify_release_merkle_bundle,
)
from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    ML_DSA_87_ALG,
    KeyPair,
    sign_envelope,
    verify_envelope,
)

CAPSULE_SCHEMA_VERSION = "1.0"
PQC_ALGS: frozenset[str] = frozenset((*BUILTIN_PQC_ALGS, ML_DSA_87_ALG))


def _sha384_hex(payload: bytes) -> str:
    return hashlib.sha384(payload).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(ts: str) -> datetime:
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _canonical_capsule_id(payload_without_id_and_sig: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(_canonical_json_bytes(payload_without_id_and_sig)).hexdigest()
    return f"sha256:{digest}"


@dataclass(frozen=True)
class CapsuleTrustPolicy:
    """Fail-closed trust policy governing capsule admission."""

    trusted_key_ids: tuple[str, ...] = ()
    revoked_key_ids: tuple[str, ...] = ()
    revoked_capsule_ids: tuple[str, ...] = ()
    require_signature: bool = True
    allow_expired: bool = False
    max_replay_steps: int = 250
    max_replay_budget_ms: float = 50.0
    forbidden_slugs: tuple[str, ...] = ()
    forbidden_usernames: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapsuleVerificationReceipt:
    """Structured receipt emitted by ``verify_and_import_capsule``."""

    status: Literal["ACCEPTED", "REJECTED"]
    capsule_id: str
    reject_reason: str
    latency_ms: float
    witness_pass_count: int
    witness_total_count: int
    leakage_clean: bool
    signature_valid: bool
    proof_valid: bool
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "capsule_id": self.capsule_id,
            "reject_reason": self.reject_reason,
            "latency_ms": float(self.latency_ms),
            "witness_pass_count": int(self.witness_pass_count),
            "witness_total_count": int(self.witness_total_count),
            "leakage_clean": bool(self.leakage_clean),
            "signature_valid": bool(self.signature_valid),
            "proof_valid": bool(self.proof_valid),
            "verified_utc": self.verified_utc,
        }


class CapsuleKeyring:
    """Pure-stdlib PQC-first (SLH-DSA + SHA-384) & HMAC-SHA256 keyring.

    Legacy ``ed25519-envelope`` is deprecated and fails closed with
    ``DEPRECATED_ALG_BLOCKED`` under default ``pqc_strict=True``.
    """

    def __init__(
        self,
        hmac_keys: Mapping[str, bytes | str] | None = None,
        ed25519_verifiers: Mapping[str, Callable[[bytes, bytes], bool]] | None = None,
        *,
        pqc_public_keys: Mapping[str, bytes] | None = None,
        pqc_verifiers: Mapping[str, Callable[[bytes, bytes], bool]] | None = None,
        pqc_strict: bool = True,
    ) -> None:
        self.pqc_strict = bool(pqc_strict)
        self._hmac_keys: dict[str, bytes] = {}
        self._pqc_public_keys: dict[str, bytes] = {}
        self._pqc_verifiers: dict[str, Callable[[bytes, bytes], bool]] = {}
        self._ed25519_verifiers: dict[str, Callable[[bytes, bytes], bool]] = {}
        if hmac_keys:
            for key_id, secret in hmac_keys.items():
                self.add_hmac_key(key_id, secret)
        if pqc_public_keys:
            for key_id, pub_key in pqc_public_keys.items():
                self.register_pqc_public_key(key_id, pub_key)
        if pqc_verifiers:
            for key_id, verifier in pqc_verifiers.items():
                self.register_pqc_verifier(key_id, verifier)
        if ed25519_verifiers:
            for key_id, verifier in ed25519_verifiers.items():
                self.register_ed25519_verifier(key_id, verifier, pqc_strict=self.pqc_strict)

    def add_hmac_key(self, key_id: str, secret: bytes | str) -> None:
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        self._hmac_keys[str(key_id)] = raw

    def register_pqc_public_key(self, key_id: str, public_key: bytes) -> None:
        if not isinstance(public_key, (bytes, bytearray)) or not public_key:
            raise ValueError("pqc public_key must be non-empty bytes")
        self._pqc_public_keys[str(key_id)] = bytes(public_key)

    def register_pqc_verifier(
        self,
        key_id: str,
        verifier: Callable[[bytes, bytes], bool],
    ) -> None:
        if not callable(verifier):
            raise TypeError("pqc verifier must be callable")
        self._pqc_verifiers[str(key_id)] = verifier

    def register_ed25519_verifier(
        self,
        key_id: str,
        verifier: Callable[[bytes, bytes], bool],
        *,
        pqc_strict: bool | None = None,
    ) -> None:
        strict = self.pqc_strict if pqc_strict is None else bool(pqc_strict)
        if strict:
            raise ValueError(
                f"{ERR_DEPRECATED_ALG_BLOCKED}: ed25519-envelope is deprecated "
                "and blocked under pqc_strict=True"
            )
        warnings.warn(
            "ed25519-envelope is deprecated; migrate to SLH-DSA via fractalpus.security.pqc_crypto",
            DeprecationWarning,
            stacklevel=2,
        )
        if not callable(verifier):
            raise TypeError("ed25519 verifier must be callable")
        self._ed25519_verifiers[str(key_id)] = verifier

    def sign_hmac(self, key_id: str, payload: bytes) -> str:
        secret = self._hmac_keys.get(str(key_id))
        if secret is None:
            raise KeyError(f"unknown HMAC key_id: {key_id}")
        return hmac.new(secret, payload, hashlib.sha256).hexdigest()

    def verify(
        self,
        algorithm: str,
        key_id: str,
        payload: bytes,
        sig_hex: str,
        *,
        pqc_strict: bool | None = None,
    ) -> bool:
        alg = str(algorithm).strip().lower()
        kid = str(key_id)
        strict = self.pqc_strict if pqc_strict is None else bool(pqc_strict)
        if alg == "hmac-sha256":
            secret = self._hmac_keys.get(kid)
            if secret is None:
                return False
            expected = hmac.new(secret, payload, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, str(sig_hex).lower())
        if alg in PQC_ALGS:
            verifier = self._pqc_verifiers.get(kid)
            try:
                sig_bytes = bytes.fromhex(str(sig_hex))
            except ValueError:
                return False
            if verifier is not None:
                try:
                    return bool(verifier(payload, sig_bytes))
                except Exception:
                    return False
            pub_key = self._pqc_public_keys.get(kid)
            if pub_key is None:
                return False
            try:
                env_json = sig_bytes.decode("utf-8")
                digest_sha384 = _sha384_hex(payload).encode("ascii")
                res = verify_envelope(env_json, pub_key, payload=digest_sha384, pqc_strict=strict)
                return bool(res.ok)
            except Exception:
                return False
        if alg == "ed25519-envelope":
            if strict:
                return False
            warnings.warn(
                "ed25519-envelope verification is deprecated; migrate to SLH-DSA",
                DeprecationWarning,
                stacklevel=2,
            )
            verifier = self._ed25519_verifiers.get(kid)
            if verifier is None:
                return False
            try:
                sig_bytes = bytes.fromhex(str(sig_hex))
            except ValueError:
                return False
            try:
                return bool(verifier(payload, sig_bytes))
            except Exception:
                return False
        return False


def verify_capsule_pqc(
    payload: bytes,
    signature: Mapping[str, Any],
    public_key: bytes | None = None,
    *,
    pqc_verifier: Callable[[bytes, bytes], bool] | None = None,
    pqc_strict: bool = True,
) -> tuple[bool, str]:
    """Verify a detached capsule signature using PQC-first (SLH-DSA + SHA-384).

    Returns ``(True, "OK")`` on valid verification, or ``(False, reason_code)``.
    Legacy ``ed25519-envelope`` fails closed with ``DEPRECATED_ALG_BLOCKED``
    under default ``pqc_strict=True``.
    """
    alg = str(signature.get("algorithm", "")).strip().lower()
    sig_hex = str(signature.get("sig_hex", "")).strip()
    if alg == "ed25519-envelope":
        if pqc_strict:
            return False, ERR_DEPRECATED_ALG_BLOCKED
        warnings.warn(
            "ed25519-envelope is deprecated; migrate to SLH-DSA via fractalpus.security.pqc_crypto",
            DeprecationWarning,
            stacklevel=2,
        )
        return False, ERR_DEPRECATED_ALG_BLOCKED
    if alg not in PQC_ALGS:
        return False, "ALGORITHM_UNSUPPORTED"
    if not sig_hex:
        return False, "SIGNATURE_INVALID"
    digest_sha384 = _sha384_hex(payload)
    declared_digest = signature.get("digest_sha384")
    if declared_digest is not None and not hmac.compare_digest(
        str(declared_digest).lower(),
        f"sha384:{digest_sha384}",
    ):
        return False, "DIGEST_MISMATCH"
    try:
        sig_bytes = bytes.fromhex(sig_hex)
    except ValueError:
        return False, "SIGNATURE_INVALID"
    if callable(pqc_verifier):
        try:
            return (True, "OK") if bool(pqc_verifier(payload, sig_bytes)) else (False, "SIGNATURE_INVALID")
        except Exception:
            return False, "SIGNATURE_INVALID"
    if not public_key:
        return False, "KEY_MISSING"
    try:
        env_json = sig_bytes.decode("utf-8")
        res = verify_envelope(
            env_json,
            bytes(public_key),
            payload=digest_sha384.encode("ascii"),
            pqc_strict=pqc_strict,
        )
        if res.ok:
            return True, "OK"
        return False, res.error_code or "SIGNATURE_INVALID"
    except Exception:
        return False, "SIGNATURE_INVALID"


@dataclass(frozen=True)
class ProofCarryingCapsule:
    """Self-contained, content-addressed, proof-carrying primitive capsule."""

    schema_version: str
    capsule_id: str
    publisher_id: str
    created_utc: str
    expiry_utc: str
    min_fractalpus_version: str
    parent_capsule_ids: tuple[str, ...]
    primitives: tuple[dict[str, Any], ...]
    proof_certificate: dict[str, Any]
    leakage_attestation_digest: str
    signature: dict[str, Any] | None = None

    def canonical_body(self) -> dict[str, Any]:
        """Payload excluding ``capsule_id`` and ``signature`` for content hashing."""
        return {
            "schema_version": str(self.schema_version),
            "publisher_id": str(self.publisher_id),
            "created_utc": str(self.created_utc),
            "expiry_utc": str(self.expiry_utc),
            "min_fractalpus_version": str(self.min_fractalpus_version),
            "parent_capsule_ids": [str(pid) for pid in self.parent_capsule_ids],
            "primitives": [dict(p) for p in self.primitives],
            "proof_certificate": dict(self.proof_certificate),
            "leakage_attestation_digest": str(self.leakage_attestation_digest),
        }

    def signing_bytes(self) -> bytes:
        """Canonical bytes covered by detached signature."""
        payload = self.canonical_body()
        payload["capsule_id"] = str(self.capsule_id)
        return _canonical_json_bytes(payload)

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_body()
        data["capsule_id"] = str(self.capsule_id)
        data["signature"] = dict(self.signature) if self.signature is not None else None
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProofCarryingCapsule:
        if not isinstance(data, Mapping):
            raise ValueError("capsule data must be a mapping")
        sig_raw = data.get("signature")
        sig = dict(sig_raw) if isinstance(sig_raw, Mapping) else None
        return cls(
            schema_version=str(data.get("schema_version", CAPSULE_SCHEMA_VERSION)),
            capsule_id=str(data["capsule_id"]),
            publisher_id=str(data["publisher_id"]),
            created_utc=str(data["created_utc"]),
            expiry_utc=str(data["expiry_utc"]),
            min_fractalpus_version=str(data.get("min_fractalpus_version", "0.1.0")),
            parent_capsule_ids=tuple(str(pid) for pid in data.get("parent_capsule_ids", ())),
            primitives=tuple(dict(p) for p in data.get("primitives", ())),
            proof_certificate=dict(data.get("proof_certificate", {})),
            leakage_attestation_digest=str(data.get("leakage_attestation_digest", "")),
            signature=sig,
        )


def build_proof_capsule(
    *,
    publisher_id: str,
    primitives: Sequence[CompressedPrimitive | Mapping[str, Any]],
    proof_certificate: Mapping[str, Any],
    expiry_utc: str,
    created_utc: str | None = None,
    min_fractalpus_version: str = "0.1.0",
    parent_capsule_ids: Sequence[str] = (),
    leakage_attestation_digest: str | None = None,
    schema_version: str = CAPSULE_SCHEMA_VERSION,
) -> ProofCarryingCapsule:
    """Construct a content-addressed ``ProofCarryingCapsule``."""
    prim_dicts = tuple(
        primitive_to_dict(p) if isinstance(p, CompressedPrimitive) else dict(p)
        for p in primitives
    )
    created = created_utc or _utc_now_iso()
    cert_dict = dict(proof_certificate)
    if leakage_attestation_digest is None:
        leakage_report = eval_firewall.scan_capsule_payload_zero_leakage(
            {
                "publisher_id": str(publisher_id),
                "primitives": list(prim_dicts),
                "proof_certificate": cert_dict,
            }
        )
        leakage_digest = leakage_report.digest_sha256
    else:
        leakage_digest = str(leakage_attestation_digest)

    draft = ProofCarryingCapsule(
        schema_version=str(schema_version),
        capsule_id="",
        publisher_id=str(publisher_id),
        created_utc=str(created),
        expiry_utc=str(expiry_utc),
        min_fractalpus_version=str(min_fractalpus_version),
        parent_capsule_ids=tuple(str(pid) for pid in parent_capsule_ids),
        primitives=prim_dicts,
        proof_certificate=cert_dict,
        leakage_attestation_digest=leakage_digest,
        signature=None,
    )
    capsule_id = _canonical_capsule_id(draft.canonical_body())
    return replace(draft, capsule_id=capsule_id)


def sign_proof_capsule(
    capsule: ProofCarryingCapsule,
    keyring: CapsuleKeyring,
    key_id: str,
) -> ProofCarryingCapsule:
    """Attach a detached HMAC-SHA256 signature to ``capsule``."""
    sig_hex = keyring.sign_hmac(key_id, capsule.signing_bytes())
    return replace(
        capsule,
        signature={
            "algorithm": "hmac-sha256",
            "key_id": str(key_id),
            "sig_hex": sig_hex,
        },
    )


class _SandboxBudgetExceeded(RuntimeError):
    """Raised when AST replay exceeds step or wall-clock budget."""


def _eval_ast_sandboxed(
    node: Any,
    env: Mapping[str, float],
    *,
    max_steps: int,
    deadline_ns: int,
) -> float:
    """Pure-Python bounded AST evaluator with zero builtins/OS/network/file access."""
    steps = 0

    def _eval(cur: Any) -> float:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            raise _SandboxBudgetExceeded("max_replay_steps_exceeded")
        if time.perf_counter_ns() > deadline_ns:
            raise _SandboxBudgetExceeded("max_replay_budget_ms_exceeded")

        op = str(getattr(cur, "op", "")).lower()
        args = getattr(cur, "args", ())
        if op == "const":
            val = args[0] if args else getattr(cur, "value", 0.0)
            return float(val)
        if op == "var":
            name = str(args[0] if args else getattr(cur, "name", ""))
            if name not in env:
                raise KeyError(f"unbound variable: {name}")
            return float(env[name])
        if op in ("neg", "abs", "sin", "cos", "tanh", "exp", "sqrt", "not"):
            child = args[0] if args else getattr(cur, "left", None)
            val = _eval(child)
            if op == "neg":
                return -val
            if op == "abs":
                return abs(val)
            if op == "sin":
                return math.sin(val)
            if op == "cos":
                return math.cos(val)
            if op == "tanh":
                return math.tanh(val)
            if op == "exp":
                return math.exp(max(-50.0, min(50.0, val)))
            if op == "sqrt":
                if val < 0.0:
                    raise ValueError("sqrt_domain_error")
                return math.sqrt(val)
            if op == "not":
                return 0.0 if val != 0.0 else 1.0
        if op in (
            "add",
            "sub",
            "mul",
            "div",
            "mod",
            "min",
            "max",
            "eq",
            "ne",
            "lt",
            "le",
            "gt",
            "ge",
            "and",
            "or",
        ):
            left = args[0] if len(args) >= 1 else getattr(cur, "left", None)
            right = args[1] if len(args) >= 2 else getattr(cur, "right", None)
            lv = _eval(left)
            rv = _eval(right)
            if op == "add":
                return lv + rv
            if op == "sub":
                return lv - rv
            if op == "mul":
                return lv * rv
            if op == "div":
                if abs(rv) < 1e-12:
                    raise ZeroDivisionError("division_by_zero")
                return lv / rv
            if op == "mod":
                if abs(rv) < 1e-12:
                    raise ZeroDivisionError("modulo_by_zero")
                return lv % rv
            if op == "min":
                return min(lv, rv)
            if op == "max":
                return max(lv, rv)
            if op == "eq":
                return 1.0 if lv == rv else 0.0
            if op == "ne":
                return 1.0 if lv != rv else 0.0
            if op == "lt":
                return 1.0 if lv < rv else 0.0
            if op == "le":
                return 1.0 if lv <= rv else 0.0
            if op == "gt":
                return 1.0 if lv > rv else 0.0
            if op == "ge":
                return 1.0 if lv >= rv else 0.0
            if op == "and":
                return 1.0 if (lv != 0.0 and rv != 0.0) else 0.0
            if op == "or":
                return 1.0 if (lv != 0.0 or rv != 0.0) else 0.0
        if op == "if":
            cond = args[0] if len(args) >= 1 else getattr(cur, "cond", None)
            then_branch = args[1] if len(args) >= 2 else getattr(cur, "then_branch", None)
            else_branch = args[2] if len(args) >= 3 else getattr(cur, "else_branch", None)
            return _eval(then_branch) if _eval(cond) != 0.0 else _eval(else_branch)
        raise ValueError(f"unsupported_ast_op:{op}")

    result = _eval(node)
    if not math.isfinite(result):
        raise ValueError("non_finite_result")
    return result


def _replay_golden_vectors(
    primitives: Sequence[CompressedPrimitive],
    proof_certificate: Mapping[str, Any],
    *,
    max_replay_steps: int,
    max_replay_budget_ms: float,
) -> tuple[bool, int, int, str]:
    """Replay golden vectors against each primitive AST in an isolated sandbox."""
    vectors = proof_certificate.get("golden_vectors", ())
    if not isinstance(vectors, Sequence) or isinstance(vectors, (str, bytes)):
        return (False, 0, 0, "invalid_golden_vectors")

    prim_by_id = {p.primitive_id: p for p in primitives}
    prim_by_name = {p.name: p for p in primitives}
    total = len(vectors)
    passed = 0
    deadline_ns = time.perf_counter_ns() + int(max_replay_budget_ms * 1_000_000)

    for vec in vectors:
        if not isinstance(vec, Mapping):
            return (False, passed, total, "invalid_golden_vector_entry")
        target = None
        if "primitive_id" in vec:
            target = prim_by_id.get(str(vec["primitive_id"]))
        elif "primitive_name" in vec:
            target = prim_by_name.get(str(vec["primitive_name"]))
        elif len(primitives) == 1:
            target = primitives[0]
        if target is None:
            return (False, passed, total, "golden_vector_target_not_found")

        raw_inputs = vec.get("inputs", {})
        if isinstance(raw_inputs, Mapping):
            env = {str(k): float(v) for k, v in raw_inputs.items()}
        elif isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, (str, bytes)):
            env = {f"_hole_{i}": float(v) for i, v in enumerate(raw_inputs)}
        else:
            return (False, passed, total, "invalid_golden_vector_inputs")
        expected = float(vec["expected"])
        tol = float(vec.get("tol", 1e-6))

        try:
            actual = _eval_ast_sandboxed(
                target.body,
                env,
                max_steps=max_replay_steps,
                deadline_ns=deadline_ns,
            )
        except Exception as exc:
            return (False, passed, total, f"replay_error:{exc}")

        if abs(actual - expected) > tol:
            return (False, passed, total, "golden_vector_mismatch")
        passed += 1

    return (True, passed, total, "ok")


def _import_into_library(
    target_library: Any,
    primitives: Sequence[CompressedPrimitive],
) -> None:
    if target_library is None:
        return
    if hasattr(target_library, "add_primitive") and callable(target_library.add_primitive):
        for prim in primitives:
            target_library.add_primitive(prim)
        return
    if isinstance(target_library, list):
        target_library.extend(primitives)
        return
    if isinstance(target_library, dict):
        for prim in primitives:
            target_library[prim.primitive_id] = prim
        return
    raise TypeError(f"unsupported target_library type: {type(target_library).__name__}")


def verify_and_import_capsule(
    bundle: ProofCarryingCapsule | Mapping[str, Any],
    trust_policy: CapsuleTrustPolicy,
    target_library: Any = None,
    *,
    keyring: CapsuleKeyring | None = None,
    now_utc: str | None = None,
) -> tuple[CapsuleVerificationReceipt, list[CompressedPrimitive]]:
    """Verify a proof-carrying capsule in 3 fail-closed steps and optionally import primitives."""
    start_ns = time.perf_counter_ns()
    verified_ts = now_utc or _utc_now_iso()

    def _reject(
        capsule_id: str,
        reason: str,
        *,
        witness_pass: int = 0,
        witness_total: int = 0,
        leakage_clean: bool = False,
        signature_valid: bool = False,
        proof_valid: bool = False,
    ) -> tuple[CapsuleVerificationReceipt, list[CompressedPrimitive]]:
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        return (
            CapsuleVerificationReceipt(
                status="REJECTED",
                capsule_id=capsule_id,
                reject_reason=reason,
                latency_ms=elapsed_ms,
                witness_pass_count=witness_pass,
                witness_total_count=witness_total,
                leakage_clean=leakage_clean,
                signature_valid=signature_valid,
                proof_valid=proof_valid,
                verified_utc=verified_ts,
            ),
            [],
        )

    try:
        capsule = (
            bundle
            if isinstance(bundle, ProofCarryingCapsule)
            else ProofCarryingCapsule.from_dict(bundle)
        )
    except Exception as exc:
        return _reject("sha256:invalid", f"malformed_capsule:{exc}")

    # Step 1: Canonical SHA-256 capsule_id + detached signature + trust policy
    expected_id = _canonical_capsule_id(capsule.canonical_body())
    if capsule.capsule_id != expected_id:
        return _reject(capsule.capsule_id, "capsule_id_mismatch")

    if capsule.capsule_id in trust_policy.revoked_capsule_ids:
        return _reject(capsule.capsule_id, "capsule_revoked")

    if not trust_policy.allow_expired:
        try:
            now_dt = _parse_iso_utc(verified_ts)
            exp_dt = _parse_iso_utc(capsule.expiry_utc)
        except Exception:
            return _reject(capsule.capsule_id, "invalid_expiry_timestamp")
        if now_dt > exp_dt:
            return _reject(capsule.capsule_id, "capsule_expired")

    sig_valid = False
    if capsule.signature is None:
        if trust_policy.require_signature:
            return _reject(capsule.capsule_id, "missing_signature")
    else:
        key_id = str(capsule.signature.get("key_id", ""))
        alg = str(capsule.signature.get("algorithm", ""))
        sig_hex = str(capsule.signature.get("sig_hex", ""))
        if key_id in trust_policy.revoked_key_ids:
            return _reject(capsule.capsule_id, "key_revoked")
        if trust_policy.trusted_key_ids and key_id not in trust_policy.trusted_key_ids:
            return _reject(capsule.capsule_id, "untrusted_key")
        if keyring is None:
            return _reject(capsule.capsule_id, "missing_keyring")
        if not keyring.verify(alg, key_id, capsule.signing_bytes(), sig_hex):
            return _reject(capsule.capsule_id, "invalid_signature")
        sig_valid = True

    # Step 2: Zero-leakage scan + Hard Privacy Rail
    canonical_body = capsule.canonical_body()
    leakage_report = eval_firewall.scan_capsule_payload_zero_leakage(
        canonical_body,
        forbidden_slugs=trust_policy.forbidden_slugs,
        forbidden_usernames=trust_policy.forbidden_usernames,
    )
    privacy_findings = scan_hard_privacy_rail(canonical_body)
    if not leakage_report.clean or privacy_findings:
        return _reject(
            capsule.capsule_id,
            "leakage_detected",
            leakage_clean=False,
            signature_valid=sig_valid,
        )

    # Step 3: Proof certificate verification + isolated bounded replay sandbox
    try:
        primitives = [primitive_from_dict(p) for p in capsule.primitives]
    except Exception as exc:
        return _reject(
            capsule.capsule_id,
            f"invalid_primitive:{exc}",
            leakage_clean=True,
            signature_valid=sig_valid,
        )

    verify_prim_fn = getattr(proof_verifier, "verify_primitive_certificate", None)
    if callable(verify_prim_fn):
        try:
            prim_cert_cls = getattr(proof_verifier, "PrimitiveProofCertificate", None)
            raw_certs = capsule.proof_certificate
            if isinstance(raw_certs, Sequence) and not isinstance(raw_certs, (str, bytes)):
                cert_list = list(raw_certs)
            else:
                cert_list = [raw_certs]

            cert_by_id: dict[str, Any] = {}
            for raw_c in cert_list:
                c_obj = (
                    prim_cert_cls.from_dict(raw_c)
                    if prim_cert_cls is not None and isinstance(raw_c, Mapping)
                    else raw_c
                )
                cid = getattr(c_obj, "primitive_id", None)
                if cid is not None:
                    cert_by_id[str(cid)] = c_obj

            for idx, prim in enumerate(primitives):
                c_obj = cert_by_id.get(prim.primitive_id)
                if c_obj is None and idx < len(cert_list):
                    raw_c = cert_list[idx]
                    c_obj = (
                        prim_cert_cls.from_dict(raw_c)
                        if prim_cert_cls is not None and isinstance(raw_c, Mapping)
                        else raw_c
                    )
                if c_obj is None:
                    return _reject(
                        capsule.capsule_id,
                        "proof_certificate_rejected:missing_primitive_certificate",
                        leakage_clean=True,
                        signature_valid=sig_valid,
                    )
                cert_ok, cert_reason = verify_prim_fn(c_obj, prim)
                if not cert_ok:
                    return _reject(
                        capsule.capsule_id,
                        f"proof_certificate_rejected:{cert_reason}",
                        leakage_clean=True,
                        signature_valid=sig_valid,
                    )
        except Exception as exc:
            return _reject(
                capsule.capsule_id,
                f"proof_verifier_error:{exc}",
                leakage_clean=True,
                signature_valid=sig_valid,
            )
    else:
        for prim in primitives:
            safety_report = proof_verifier.verify_ast_node_safety(prim.body, {})
            if not safety_report.proved:
                return _reject(
                    capsule.capsule_id,
                    "primitive_safety_failed",
                    leakage_clean=True,
                    signature_valid=sig_valid,
                )

    replay_ok, pass_count, total_count, replay_reason = _replay_golden_vectors(
        primitives,
        capsule.proof_certificate,
        max_replay_steps=trust_policy.max_replay_steps,
        max_replay_budget_ms=trust_policy.max_replay_budget_ms,
    )
    if not replay_ok:
        return _reject(
            capsule.capsule_id,
            replay_reason,
            witness_pass=pass_count,
            witness_total=total_count,
            leakage_clean=True,
            signature_valid=sig_valid,
            proof_valid=False,
        )

    _import_into_library(target_library, primitives)
    elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
    return (
        CapsuleVerificationReceipt(
            status="ACCEPTED",
            capsule_id=capsule.capsule_id,
            reject_reason="",
            latency_ms=elapsed_ms,
            witness_pass_count=pass_count,
            witness_total_count=total_count,
            leakage_clean=True,
            signature_valid=sig_valid,
            proof_valid=True,
            verified_utc=verified_ts,
        ),
        primitives,
    )


class CapsuleLedger:
    """Content-addressed capsule ledger with revocation, lineage, and optional JSON/JSONL persistence."""

    def __init__(self, storage_path: str | Path | None = None) -> None:
        self._storage_path = Path(storage_path) if storage_path is not None else None
        self._capsules: dict[str, ProofCarryingCapsule] = {}
        self._receipts: dict[str, CapsuleVerificationReceipt] = {}
        self._revoked: set[str] = set()
        if self._storage_path is not None and self._storage_path.exists():
            self._load()

    def admit_verified(
        self,
        capsule: ProofCarryingCapsule,
        receipt: CapsuleVerificationReceipt,
    ) -> bool:
        if (
            receipt.status != "ACCEPTED"
            or receipt.capsule_id != capsule.capsule_id
            or receipt.leakage_clean is not True
            or receipt.proof_valid is not True
            or receipt.signature_valid is not True
        ):
            return False
        if capsule.capsule_id in self._revoked:
            return False
        self._capsules[capsule.capsule_id] = capsule
        self._receipts[capsule.capsule_id] = receipt
        self._persist()
        return True

    def revoke(self, capsule_id: str) -> bool:
        cid = str(capsule_id)
        already = cid in self._revoked
        self._revoked.add(cid)
        self._persist()
        return not already

    def is_revoked(self, capsule_id: str) -> bool:
        return str(capsule_id) in self._revoked

    def get(self, capsule_id: str) -> ProofCarryingCapsule | None:
        return self._capsules.get(str(capsule_id))

    def lineage_of(self, capsule_id: str) -> tuple[str, ...]:
        visited: list[str] = []
        seen: set[str] = set()
        stack = [str(capsule_id)]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            cap = self._capsules.get(cur)
            if cap is None:
                continue
            for pid in cap.parent_capsule_ids:
                if pid not in seen:
                    visited.append(pid)
                    stack.append(pid)
        return tuple(visited)

    def list_active(self) -> list[ProofCarryingCapsule]:
        return [
            cap
            for cid, cap in self._capsules.items()
            if cid not in self._revoked
        ]

    def _persist(self) -> None:
        if self._storage_path is None:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        if self._storage_path.suffix.lower() == ".jsonl":
            lines = [
                json.dumps(
                    {
                        "capsule": cap.to_dict(),
                        "receipt": self._receipts[cid].to_dict(),
                        "revoked": cid in self._revoked,
                    },
                    sort_keys=True,
                )
                for cid, cap in self._capsules.items()
            ]
            self._storage_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        else:
            payload = {
                "capsules": {cid: cap.to_dict() for cid, cap in self._capsules.items()},
                "receipts": {cid: rec.to_dict() for cid, rec in self._receipts.items()},
                "revoked": sorted(self._revoked),
            }
            self._storage_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def _load(self) -> None:
        if self._storage_path is None or not self._storage_path.exists():
            return
        text = self._storage_path.read_text(encoding="utf-8").strip()
        if not text:
            return
        if self._storage_path.suffix.lower() == ".jsonl":
            for line in text.splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                cap = ProofCarryingCapsule.from_dict(row["capsule"])
                rec_data = row["receipt"]
                rec = CapsuleVerificationReceipt(**rec_data)
                self._capsules[cap.capsule_id] = cap
                self._receipts[cap.capsule_id] = rec
                if row.get("revoked"):
                    self._revoked.add(cap.capsule_id)
        else:
            data = json.loads(text)
            for cid, cap_dict in data.get("capsules", {}).items():
                self._capsules[cid] = ProofCarryingCapsule.from_dict(cap_dict)
            for cid, rec_dict in data.get("receipts", {}).items():
                self._receipts[cid] = CapsuleVerificationReceipt(**rec_dict)
            self._revoked.update(str(cid) for cid in data.get("revoked", ()))


# ---------------------------------------------------------------------------
# Eval Receipt Attestation (EvaluatorManifest + EvalReceiptCapsule + ReplayGuard)
# ---------------------------------------------------------------------------

EVAL_RECEIPT_SCHEMA_VERSION = "1.0"
_EVAL_RECEIPT_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "capsule_id",
        "receipt_kind",
        "manifest_digest",
        "evaluator_id",
        "evaluator_version",
        "nonce",
        "issued_utc",
        "expires_utc",
        "payload_digest_sha256",
        "receipt_payload",
        "signature",
    }
)


def _normalize_signing_key(signing_key: bytes | str | None) -> bytes:
    if signing_key is None:
        return b""
    if isinstance(signing_key, str):
        return signing_key.encode("utf-8")
    if isinstance(signing_key, (bytes, bytearray)):
        return bytes(signing_key)
    raise TypeError("signing_key must be bytes or str")


def _extract_receipt_payload(receipt_payload: Any) -> dict[str, Any]:
    if isinstance(receipt_payload, Mapping):
        return dict(receipt_payload)
    to_dict = getattr(receipt_payload, "to_dict", None)
    if callable(to_dict):
        res = to_dict()
        if isinstance(res, Mapping):
            return dict(res)
    raise TypeError("receipt_payload must be a mapping or expose a .to_dict() method")


@dataclass(frozen=True)
class EvaluatorManifest:
    """Immutable manifest binding evaluator identity, code digest, policy digest, and allowed receipt kinds."""

    evaluator_id: str
    evaluator_version: str
    code_digest_sha256: str
    allowed_receipt_kinds: tuple[str, ...]
    policy_digest_sha256: str

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "evaluator_id": str(self.evaluator_id),
            "evaluator_version": str(self.evaluator_version),
            "code_digest_sha256": str(self.code_digest_sha256),
            "allowed_receipt_kinds": [str(k) for k in self.allowed_receipt_kinds],
            "policy_digest_sha256": str(self.policy_digest_sha256),
        }

    @property
    def manifest_digest(self) -> str:
        digest = hashlib.sha256(_canonical_json_bytes(self.canonical_dict())).hexdigest()
        return f"sha256:{digest}"

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_dict()
        data["manifest_digest"] = self.manifest_digest
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvaluatorManifest:
        if not isinstance(data, Mapping):
            raise ValueError("manifest data must be a mapping")
        return cls(
            evaluator_id=str(data["evaluator_id"]),
            evaluator_version=str(data["evaluator_version"]),
            code_digest_sha256=str(data["code_digest_sha256"]),
            allowed_receipt_kinds=tuple(str(k) for k in data.get("allowed_receipt_kinds", ())),
            policy_digest_sha256=str(data["policy_digest_sha256"]),
        )


@dataclass(frozen=True)
class EvalReceiptVerificationResult:
    """Fail-closed verification outcome for an ``EvalReceiptCapsule``."""

    valid: bool
    reason_code: str
    detail: str
    capsule_id: str
    manifest_digest: str
    receipt_kind: str
    nonce: str
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": bool(self.valid),
            "reason_code": self.reason_code,
            "detail": self.detail,
            "capsule_id": self.capsule_id,
            "manifest_digest": self.manifest_digest,
            "receipt_kind": self.receipt_kind,
            "nonce": self.nonce,
            "verified_utc": self.verified_utc,
        }


class ReceiptReplayGuard:
    """Fail-closed replay guard tracking seen nonces and capsule IDs."""

    def __init__(
        self,
        seen_nonces: Iterable[str] = (),
        seen_capsule_ids: Iterable[str] = (),
    ) -> None:
        self._seen_nonces: set[str] = {str(n) for n in seen_nonces if str(n)}
        self._seen_capsule_ids: set[str] = {str(c) for c in seen_capsule_ids if str(c)}

    def has_seen(self, nonce: str, capsule_id: str) -> bool:
        return str(nonce) in self._seen_nonces or str(capsule_id) in self._seen_capsule_ids

    def record(self, nonce: str, capsule_id: str) -> None:
        if nonce:
            self._seen_nonces.add(str(nonce))
        if capsule_id:
            self._seen_capsule_ids.add(str(capsule_id))

    def check_and_record(self, nonce: str, capsule_id: str) -> bool:
        if self.has_seen(nonce, capsule_id):
            return False
        self.record(nonce, capsule_id)
        return True

    @property
    def seen_nonces(self) -> frozenset[str]:
        return frozenset(self._seen_nonces)

    @property
    def seen_capsule_ids(self) -> frozenset[str]:
        return frozenset(self._seen_capsule_ids)


@dataclass(frozen=True)
class EvalReceiptCapsule:
    """Cryptographically attested eval receipt bound to an ``EvaluatorManifest`` and nonce."""

    schema_version: str
    capsule_id: str
    receipt_kind: str
    manifest_digest: str
    evaluator_id: str
    evaluator_version: str
    nonce: str
    issued_utc: str
    expires_utc: str
    payload_digest_sha256: str
    receipt_payload: dict[str, Any]
    signature: dict[str, Any] | None = None

    def canonical_body(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "receipt_kind": str(self.receipt_kind),
            "manifest_digest": str(self.manifest_digest),
            "evaluator_id": str(self.evaluator_id),
            "evaluator_version": str(self.evaluator_version),
            "nonce": str(self.nonce),
            "issued_utc": str(self.issued_utc),
            "expires_utc": str(self.expires_utc),
            "payload_digest_sha256": str(self.payload_digest_sha256),
            "receipt_payload": dict(self.receipt_payload),
        }

    def signing_bytes(self) -> bytes:
        payload = self.canonical_body()
        payload["capsule_id"] = str(self.capsule_id)
        return _canonical_json_bytes(payload)

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_body()
        data["capsule_id"] = str(self.capsule_id)
        data["signature"] = dict(self.signature) if self.signature is not None else None
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvalReceiptCapsule:
        if not isinstance(data, Mapping):
            raise ValueError("eval receipt capsule must be a mapping")
        extra_keys = set(data.keys()) - _EVAL_RECEIPT_ALLOWED_KEYS
        if extra_keys:
            raise ValueError(f"unexpected fields in eval receipt capsule: {sorted(extra_keys)}")
        sig_raw = data.get("signature")
        sig = dict(sig_raw) if isinstance(sig_raw, Mapping) else None
        payload_raw = data.get("receipt_payload")
        if not isinstance(payload_raw, Mapping):
            raise ValueError("receipt_payload must be a mapping")
        return cls(
            schema_version=str(data.get("schema_version", EVAL_RECEIPT_SCHEMA_VERSION)),
            capsule_id=str(data["capsule_id"]),
            receipt_kind=str(data["receipt_kind"]),
            manifest_digest=str(data["manifest_digest"]),
            evaluator_id=str(data["evaluator_id"]),
            evaluator_version=str(data["evaluator_version"]),
            nonce=str(data["nonce"]),
            issued_utc=str(data["issued_utc"]),
            expires_utc=str(data["expires_utc"]),
            payload_digest_sha256=str(data["payload_digest_sha256"]),
            receipt_payload=dict(payload_raw),
            signature=sig,
        )


def attest_eval_receipt(
    receipt_payload: Any,
    manifest: EvaluatorManifest,
    signing_key: bytes | str,
    *,
    nonce: str | None = None,
    receipt_kind: str = "release_run",
    ttl_seconds: int = 3600,
    issued_utc: str | None = None,
    algorithm: str = "hmac-sha256",
    key_id: str = "default",
    pqc_signer: Callable[[bytes], bytes] | None = None,
    pqc_keypair: KeyPair | None = None,
    ed25519_signer: Callable[[bytes], bytes] | None = None,
    pqc_strict: bool = True,
) -> EvalReceiptCapsule:
    """Sign and bind an evaluation receipt to an ``EvaluatorManifest``, nonce, and TTL."""
    if not isinstance(manifest, EvaluatorManifest):
        raise TypeError("manifest must be an EvaluatorManifest")
    if receipt_kind not in manifest.allowed_receipt_kinds:
        raise ValueError(f"receipt_kind {receipt_kind!r} not allowed by manifest")
    if int(ttl_seconds) <= 0:
        raise ValueError("ttl_seconds must be positive")

    payload_dict = _extract_receipt_payload(receipt_payload)
    active_nonce = nonce if nonce is not None else secrets.token_hex(16)
    if not str(active_nonce).strip():
        raise ValueError("nonce must be non-empty")

    issued_ts = issued_utc or _utc_now_iso()
    issued_dt = _parse_iso_utc(issued_ts)
    expires_dt = issued_dt + timedelta(seconds=int(ttl_seconds))
    expires_ts = expires_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    payload_digest = f"sha256:{hashlib.sha256(_canonical_json_bytes(payload_dict)).hexdigest()}"

    draft = EvalReceiptCapsule(
        schema_version=EVAL_RECEIPT_SCHEMA_VERSION,
        capsule_id="",
        receipt_kind=str(receipt_kind),
        manifest_digest=manifest.manifest_digest,
        evaluator_id=manifest.evaluator_id,
        evaluator_version=manifest.evaluator_version,
        nonce=str(active_nonce),
        issued_utc=issued_ts,
        expires_utc=expires_ts,
        payload_digest_sha256=payload_digest,
        receipt_payload=payload_dict,
        signature=None,
    )
    capsule_id = _canonical_capsule_id(draft.canonical_body())
    bound = replace(draft, capsule_id=capsule_id)

    alg = str(algorithm).strip().lower()
    sig_meta: dict[str, Any] = {
        "algorithm": alg,
        "key_id": str(key_id),
    }
    if alg == "hmac-sha256":
        raw_key = _normalize_signing_key(signing_key)
        if not raw_key:
            raise ValueError("signing_key must be non-empty for hmac-sha256")
        sig_hex = hmac.new(raw_key, bound.signing_bytes(), hashlib.sha256).hexdigest()
    elif alg in PQC_ALGS:
        payload_bytes = bound.signing_bytes()
        digest_sha384 = _sha384_hex(payload_bytes)
        sig_meta["digest_sha384"] = f"sha384:{digest_sha384}"
        if pqc_keypair is not None:
            env = sign_envelope(
                digest_sha384.encode("ascii"),
                pqc_keypair,
                alg=alg,
                pqc_strict=pqc_strict,
            )
            sig_hex = env.to_json().encode("utf-8").hex()
        elif callable(pqc_signer):
            sig_hex = bytes(pqc_signer(payload_bytes)).hex()
        else:
            raise ValueError(f"pqc_keypair or pqc_signer is required for {alg}")
    elif alg == "ed25519-envelope":
        if pqc_strict:
            raise ValueError(
                f"{ERR_DEPRECATED_ALG_BLOCKED}: ed25519-envelope is deprecated "
                "and blocked under pqc_strict=True"
            )
        warnings.warn(
            "ed25519-envelope is deprecated; migrate to SLH-DSA via fractalpus.security.pqc_crypto",
            DeprecationWarning,
            stacklevel=2,
        )
        if not callable(ed25519_signer):
            raise ValueError("ed25519_signer callable is required for ed25519-envelope")
        sig_hex = bytes(ed25519_signer(bound.signing_bytes())).hex()
    else:
        raise ValueError(f"unsupported algorithm: {algorithm}")

    sig_meta["sig_hex"] = sig_hex
    return replace(bound, signature=sig_meta)


def verify_eval_receipt_capsule(
    capsule: EvalReceiptCapsule | Mapping[str, Any],
    expected_manifest: EvaluatorManifest | None,
    signing_key: bytes | str | None,
    *,
    seen_nonces: ReceiptReplayGuard | set[str] | None = None,
    now_utc: str | None = None,
    max_clock_skew_seconds: int = 60,
    pqc_verifier: Callable[[bytes, bytes], bool] | None = None,
    pqc_public_key: bytes | None = None,
    ed25519_verifier: Callable[[bytes, bytes], bool] | None = None,
    pqc_strict: bool = True,
) -> EvalReceiptVerificationResult:
    """Fail-closed verification of an ``EvalReceiptCapsule`` against its expected manifest and replay guard."""
    verified_ts = now_utc or _utc_now_iso()

    def _fail(
        reason_code: str,
        detail: str,
        *,
        capsule_id: str = "",
        manifest_digest: str = "",
        receipt_kind: str = "",
        nonce: str = "",
    ) -> EvalReceiptVerificationResult:
        return EvalReceiptVerificationResult(
            valid=False,
            reason_code=reason_code,
            detail=detail,
            capsule_id=capsule_id,
            manifest_digest=manifest_digest,
            receipt_kind=receipt_kind,
            nonce=nonce,
            verified_utc=verified_ts,
        )

    if not isinstance(expected_manifest, EvaluatorManifest):
        return _fail("UNBOUND_MANIFEST", "expected_manifest must be an EvaluatorManifest")

    try:
        cap = (
            capsule
            if isinstance(capsule, EvalReceiptCapsule)
            else EvalReceiptCapsule.from_dict(capsule)
        )
    except Exception as exc:
        return _fail("MALFORMED_CAPSULE", f"malformed eval receipt capsule: {exc}")

    if not cap.manifest_digest or not cap.manifest_digest.startswith("sha256:"):
        return _fail(
            "UNBOUND_MANIFEST",
            "capsule is missing a valid manifest_digest",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if (
        cap.manifest_digest != expected_manifest.manifest_digest
        or cap.evaluator_id != expected_manifest.evaluator_id
        or cap.evaluator_version != expected_manifest.evaluator_version
    ):
        return _fail(
            "MANIFEST_MISMATCH",
            "capsule manifest binding does not match expected_manifest",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if cap.receipt_kind not in expected_manifest.allowed_receipt_kinds:
        return _fail(
            "KIND_NOT_ALLOWED",
            f"receipt_kind {cap.receipt_kind!r} is not permitted by manifest",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if not cap.nonce or not cap.nonce.strip():
        return _fail(
            "INVALID_NONCE",
            "capsule nonce must be non-empty",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    expected_payload_digest = (
        f"sha256:{hashlib.sha256(_canonical_json_bytes(cap.receipt_payload)).hexdigest()}"
    )
    if not hmac.compare_digest(cap.payload_digest_sha256, expected_payload_digest):
        return _fail(
            "PAYLOAD_TAMPERED",
            "receipt_payload digest does not match payload_digest_sha256",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    expected_capsule_id = _canonical_capsule_id(cap.canonical_body())
    if not hmac.compare_digest(cap.capsule_id, expected_capsule_id):
        return _fail(
            "CAPSULE_ID_MISMATCH",
            "capsule_id does not match canonical body digest",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if not isinstance(cap.signature, Mapping):
        return _fail(
            "MISSING_SIGNATURE",
            "capsule signature is missing",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    alg = str(cap.signature.get("algorithm", "")).strip().lower()
    sig_hex = str(cap.signature.get("sig_hex", "")).strip()
    if not sig_hex:
        return _fail(
            "MISSING_SIGNATURE",
            "capsule signature sig_hex is empty",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if alg == "hmac-sha256":
        try:
            raw_key = _normalize_signing_key(signing_key)
        except TypeError as exc:
            return _fail(
                "KEY_MISSING",
                str(exc),
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
        if not raw_key:
            return _fail(
                "KEY_MISSING",
                "signing_key must be non-empty",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
        expected_sig = hmac.new(raw_key, cap.signing_bytes(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, sig_hex.lower()):
            return _fail(
                "SIGNATURE_INVALID",
                "HMAC-SHA256 signature verification failed",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
    elif alg in PQC_ALGS:
        ok, err_code = verify_capsule_pqc(
            cap.signing_bytes(),
            cap.signature or {},
            pqc_public_key,
            pqc_verifier=pqc_verifier,
            pqc_strict=pqc_strict,
        )
        if not ok:
            return _fail(
                err_code,
                f"{alg} signature verification failed ({err_code})",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
    elif alg == "ed25519-envelope":
        if pqc_strict:
            return _fail(
                ERR_DEPRECATED_ALG_BLOCKED,
                "ed25519-envelope is deprecated and blocked under pqc_strict=True",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
        warnings.warn(
            "ed25519-envelope verification is deprecated; migrate to SLH-DSA",
            DeprecationWarning,
            stacklevel=2,
        )
        if not callable(ed25519_verifier):
            return _fail(
                "SIGNATURE_INVALID",
                "ed25519_verifier is required for ed25519-envelope capsules",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
        try:
            sig_bytes = bytes.fromhex(sig_hex)
            ok = bool(ed25519_verifier(cap.signing_bytes(), sig_bytes))
        except Exception:
            ok = False
        if not ok:
            return _fail(
                "SIGNATURE_INVALID",
                "ed25519-envelope signature verification failed",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
    else:
        return _fail(
            "ALGORITHM_UNSUPPORTED",
            f"unsupported signature algorithm: {alg!r}",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    try:
        now_dt = _parse_iso_utc(verified_ts)
        issued_dt = _parse_iso_utc(cap.issued_utc)
        expires_dt = _parse_iso_utc(cap.expires_utc)
    except Exception:
        return _fail(
            "INVALID_TIMESTAMP",
            "capsule issued_utc or expires_utc is not a valid ISO-8601 UTC timestamp",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if expires_dt <= issued_dt:
        return _fail(
            "INVALID_TIMESTAMP",
            "capsule expires_utc must be strictly after issued_utc",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if now_dt > expires_dt:
        return _fail(
            "EXPIRED",
            "capsule has expired",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if issued_dt > now_dt + timedelta(seconds=int(max_clock_skew_seconds)):
        return _fail(
            "FUTURE_ISSUED",
            "capsule issued_utc exceeds allowed future clock skew",
            capsule_id=cap.capsule_id,
            manifest_digest=cap.manifest_digest,
            receipt_kind=cap.receipt_kind,
            nonce=cap.nonce,
        )

    if isinstance(seen_nonces, ReceiptReplayGuard):
        if not seen_nonces.check_and_record(cap.nonce, cap.capsule_id):
            return _fail(
                "REPLAY_DETECTED",
                "nonce or capsule_id has already been verified",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
    elif isinstance(seen_nonces, set):
        if cap.nonce in seen_nonces or cap.capsule_id in seen_nonces:
            return _fail(
                "REPLAY_DETECTED",
                "nonce or capsule_id has already been seen",
                capsule_id=cap.capsule_id,
                manifest_digest=cap.manifest_digest,
                receipt_kind=cap.receipt_kind,
                nonce=cap.nonce,
            )
        seen_nonces.add(cap.nonce)

    return EvalReceiptVerificationResult(
        valid=True,
        reason_code="OK",
        detail="eval receipt capsule verified",
        capsule_id=cap.capsule_id,
        manifest_digest=cap.manifest_digest,
        receipt_kind=cap.receipt_kind,
        nonce=cap.nonce,
        verified_utc=verified_ts,
    )


# ---------------------------------------------------------------------------
# Merkle-Rooted Release Proof-Carrying Capsule V1
# ---------------------------------------------------------------------------

RELEASE_CAPSULE_SCHEMA_VERSION = "1.0.0"
CANONICAL_RELEASE_MERKLE_LEAVES: tuple[str, ...] = (
    "arena_pareto",
    "artifact_checksums",
    "chaos_axis4",
    "pc2_containment",
)


def _is_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
        return True
    except ValueError:
        return False


def _is_finite_real(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _sha256_file_hex(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_safe_artifact_name(name: str) -> bool:
    if not name or not isinstance(name, str):
        return False
    if name in (".", ".."):
        return False
    if "/" in name or "\\" in name or ":" in name:
        return False
    if Path(name).is_absolute():
        return False
    return True


def _extract_artifact_checksums_leaf(
    leaf: Mapping[str, Any],
) -> tuple[dict[str, str], str | None, list[str]]:
    """Extract (artifacts_map, sha256sums_sha256, errors) from artifact_checksums leaf."""
    errors: list[str] = []
    sha256sums_raw = leaf.get("sha256sums_sha256")
    sha256sums_expected: str | None = None
    if sha256sums_raw is not None:
        if _is_sha256_hex(sha256sums_raw):
            sha256sums_expected = str(sha256sums_raw).lower()
        else:
            errors.append("invalid sha256sums_sha256 digest in artifact_checksums leaf")

    artifacts_map: dict[str, str] = {}
    nested = leaf.get("artifacts")
    if isinstance(nested, Mapping):
        for fname, digest in nested.items():
            name_s = str(fname)
            if not _is_safe_artifact_name(name_s):
                errors.append(f"unsafe artifact filename: {name_s!r}")
                continue
            if not _is_sha256_hex(digest):
                errors.append(f"invalid sha256 digest for artifact {name_s!r}")
                continue
            artifacts_map[name_s] = str(digest).lower()
    else:
        for fname, digest in leaf.items():
            name_s = str(fname)
            if name_s == "sha256sums_sha256":
                continue
            if not _is_safe_artifact_name(name_s):
                errors.append(f"unsafe artifact filename: {name_s!r}")
                continue
            if not _is_sha256_hex(digest):
                errors.append(f"invalid sha256 digest for artifact {name_s!r}")
                continue
            artifacts_map[name_s] = str(digest).lower()

    if not artifacts_map and not errors:
        errors.append("artifact_checksums leaf contains no artifacts")
    return artifacts_map, sha256sums_expected, errors


def _parse_sha256sums_text(text: str) -> tuple[dict[str, str], list[str]]:
    entries: dict[str, str] = {}
    errors: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"malformed SHA256SUMS.txt line {lineno}")
            continue
        digest, fname = parts[0].strip().lower(), parts[1].strip()
        if fname.startswith("*"):
            fname = fname[1:]
        if not _is_sha256_hex(digest):
            errors.append(f"invalid digest on SHA256SUMS.txt line {lineno}")
            continue
        if not _is_safe_artifact_name(fname):
            errors.append(f"unsafe filename on SHA256SUMS.txt line {lineno}: {fname!r}")
            continue
        entries[fname] = digest
    return entries, errors


@dataclass(frozen=True)
class ProofCarryingCapsuleV1:
    """Merkle-rooted, zero-leakage, signed release proof-carrying capsule (v1.0.0)."""

    schema_version: str
    capsule_id: str
    version: str
    tag: str
    commit_sha: str
    publisher_id: str
    created_utc: str
    expiry_utc: str
    merkle_root: str
    merkle_bundle: dict[str, Any]
    leakage_attestation_digest: str
    signature: dict[str, Any] | None = None

    def canonical_body(self) -> dict[str, Any]:
        """Payload excluding ``capsule_id`` and ``signature`` for content hashing."""
        return {
            "schema_version": str(self.schema_version),
            "version": str(self.version),
            "tag": str(self.tag),
            "commit_sha": str(self.commit_sha),
            "publisher_id": str(self.publisher_id),
            "created_utc": str(self.created_utc),
            "expiry_utc": str(self.expiry_utc),
            "merkle_root": str(self.merkle_root),
            "merkle_bundle": dict(self.merkle_bundle),
            "leakage_attestation_digest": str(self.leakage_attestation_digest),
        }

    def signing_bytes(self) -> bytes:
        """Canonical bytes covered by detached signature."""
        payload = self.canonical_body()
        payload["capsule_id"] = str(self.capsule_id)
        return _canonical_json_bytes(payload)

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_body()
        data["capsule_id"] = str(self.capsule_id)
        data["signature"] = dict(self.signature) if self.signature is not None else None
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProofCarryingCapsuleV1:
        if not isinstance(data, Mapping):
            raise ValueError("release capsule data must be a mapping")
        bundle_raw = data.get("merkle_bundle")
        if not isinstance(bundle_raw, Mapping):
            raise ValueError("merkle_bundle must be a mapping")
        sig_raw = data.get("signature")
        if sig_raw is not None and not isinstance(sig_raw, Mapping):
            raise ValueError("signature must be a mapping or null")
        return cls(
            schema_version=str(data["schema_version"]),
            capsule_id=str(data["capsule_id"]),
            version=str(data["version"]),
            tag=str(data["tag"]),
            commit_sha=str(data["commit_sha"]),
            publisher_id=str(data["publisher_id"]),
            created_utc=str(data["created_utc"]),
            expiry_utc=str(data["expiry_utc"]),
            merkle_root=str(data["merkle_root"]),
            merkle_bundle=dict(bundle_raw),
            leakage_attestation_digest=str(data["leakage_attestation_digest"]),
            signature=dict(sig_raw) if isinstance(sig_raw, Mapping) else None,
        )


ReleaseProofCapsuleV1 = ProofCarryingCapsuleV1


@dataclass(frozen=True)
class ReleaseCapsuleVerificationReceipt:
    """Structured fail-closed receipt emitted by ``verify_release_proof_capsule_v1``."""

    verified: bool
    status: Literal["ACCEPTED", "REJECTED"]
    capsule_id: str
    version: str
    merkle_root: str
    reject_reason: str
    errors: tuple[str, ...]
    latency_ms: float
    signature_valid: bool
    merkle_valid: bool
    privacy_clean: bool
    chaos_axis4_valid: bool
    pc2_containment_valid: bool
    artifacts_verified_count: int
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": bool(self.verified),
            "status": self.status,
            "capsule_id": self.capsule_id,
            "version": self.version,
            "merkle_root": self.merkle_root,
            "reject_reason": self.reject_reason,
            "errors": list(self.errors),
            "latency_ms": float(self.latency_ms),
            "signature_valid": bool(self.signature_valid),
            "merkle_valid": bool(self.merkle_valid),
            "privacy_clean": bool(self.privacy_clean),
            "chaos_axis4_valid": bool(self.chaos_axis4_valid),
            "pc2_containment_valid": bool(self.pc2_containment_valid),
            "artifacts_verified_count": int(self.artifacts_verified_count),
            "verified_utc": self.verified_utc,
        }


def build_release_proof_capsule_v1(
    *,
    version: str,
    commit_sha: str,
    arena_pareto: Mapping[str, Any],
    chaos_axis4: Mapping[str, Any],
    pc2_containment: Mapping[str, Any],
    artifact_checksums: Mapping[str, Any],
    tag: str | None = None,
    publisher_id: str = "fractalpus-release-train",
    created_utc: str | None = None,
    expiry_utc: str | None = None,
    ttl_days: int = 365,
    schema_version: str = RELEASE_CAPSULE_SCHEMA_VERSION,
) -> ProofCarryingCapsuleV1:
    """Build a Merkle-rooted ``ProofCarryingCapsuleV1`` over the 4 canonical release leaves."""
    for label, leaf in (
        ("arena_pareto", arena_pareto),
        ("artifact_checksums", artifact_checksums),
        ("chaos_axis4", chaos_axis4),
        ("pc2_containment", pc2_containment),
    ):
        if not isinstance(leaf, Mapping):
            raise TypeError(f"{label} leaf must be a mapping")

    leaves: dict[str, dict[str, Any]] = {
        "arena_pareto": dict(arena_pareto),
        "artifact_checksums": dict(artifact_checksums),
        "chaos_axis4": dict(chaos_axis4),
        "pc2_containment": dict(pc2_containment),
    }
    bundle: ReleaseMerkleBundle = build_release_merkle_tree(leaves)

    created = created_utc or _utc_now_iso()
    if expiry_utc is None:
        exp_dt = _parse_iso_utc(created) + timedelta(days=int(ttl_days))
        expiry = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        expiry = str(expiry_utc)
    resolved_tag = str(tag) if tag is not None else f"v{version}"

    scan_payload = {
        "version": str(version),
        "tag": resolved_tag,
        "commit_sha": str(commit_sha),
        "publisher_id": str(publisher_id),
        "leaves": leaves,
    }
    privacy_findings = scan_hard_privacy_rail(scan_payload)
    if privacy_findings:
        raise ValueError(f"hard privacy rail violation: {privacy_findings[0]}")
    leakage_report = eval_firewall.scan_capsule_payload_zero_leakage(scan_payload)

    draft = ProofCarryingCapsuleV1(
        schema_version=str(schema_version),
        capsule_id="",
        version=str(version),
        tag=resolved_tag,
        commit_sha=str(commit_sha),
        publisher_id=str(publisher_id),
        created_utc=str(created),
        expiry_utc=expiry,
        merkle_root=bundle.merkle_root,
        merkle_bundle=bundle.to_dict(),
        leakage_attestation_digest=leakage_report.digest_sha256,
        signature=None,
    )
    capsule_id = _canonical_capsule_id(draft.canonical_body())
    return replace(draft, capsule_id=capsule_id)


def sign_release_proof_capsule_v1(
    capsule: ProofCarryingCapsuleV1,
    keyring: CapsuleKeyring,
    key_id: str,
    *,
    algorithm: str = "hmac-sha256",
    pqc_signer: Callable[[bytes], bytes] | None = None,
    pqc_keypair: KeyPair | None = None,
    ed25519_signer: Callable[[bytes], bytes] | None = None,
    pqc_strict: bool = True,
) -> ProofCarryingCapsuleV1:
    """Attach a detached signature (PQC-first ``SLH-DSA`` + ``SHA-384`` or ``hmac-sha256``)."""
    alg = str(algorithm).strip().lower()
    payload = capsule.signing_bytes()
    sig_meta: dict[str, Any] = {
        "algorithm": alg,
        "key_id": str(key_id),
    }
    if alg == "hmac-sha256":
        sig_hex = keyring.sign_hmac(key_id, payload)
    elif alg in PQC_ALGS:
        digest_sha384 = _sha384_hex(payload)
        sig_meta["digest_sha384"] = f"sha384:{digest_sha384}"
        if pqc_keypair is not None:
            env = sign_envelope(
                digest_sha384.encode("ascii"),
                pqc_keypair,
                alg=alg,
                pqc_strict=pqc_strict,
            )
            sig_hex = env.to_json().encode("utf-8").hex()
        elif callable(pqc_signer):
            sig_hex = bytes(pqc_signer(payload)).hex()
        else:
            raise ValueError(f"pqc_keypair or pqc_signer is required for {alg}")
    elif alg == "ed25519-envelope":
        if pqc_strict:
            raise ValueError(
                f"{ERR_DEPRECATED_ALG_BLOCKED}: ed25519-envelope is deprecated "
                "and blocked under pqc_strict=True"
            )
        warnings.warn(
            "ed25519-envelope is deprecated; migrate to SLH-DSA via fractalpus.security.pqc_crypto",
            DeprecationWarning,
            stacklevel=2,
        )
        if not callable(ed25519_signer):
            raise ValueError("ed25519_signer callable is required for ed25519-envelope")
        sig_hex = bytes(ed25519_signer(payload)).hex()
    else:
        raise ValueError(f"unsupported signature algorithm: {algorithm}")

    sig_meta["sig_hex"] = sig_hex
    return replace(capsule, signature=sig_meta)


def verify_release_proof_capsule_v1(
    capsule: ProofCarryingCapsuleV1 | Mapping[str, Any],
    *,
    keyring: CapsuleKeyring | None = None,
    trust_policy: CapsuleTrustPolicy | None = None,
    dist_dir: Path | str | None = None,
    require_signature: bool = True,
    now_utc: str | None = None,
    max_latency_ms: float | None = 50.0,
) -> ReleaseCapsuleVerificationReceipt:
    """Fail-closed offline verification of a ``ProofCarryingCapsuleV1``."""
    start_ns = time.perf_counter_ns()
    verified_ts = now_utc or _utc_now_iso()

    def _reject(
        reason: str,
        errors: Sequence[str] = (),
        *,
        capsule_id: str = "",
        version: str = "",
        merkle_root: str = "",
        signature_valid: bool = False,
        merkle_valid: bool = False,
        privacy_clean: bool = False,
        chaos_axis4_valid: bool = False,
        pc2_containment_valid: bool = False,
        artifacts_verified_count: int = 0,
    ) -> ReleaseCapsuleVerificationReceipt:
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        err_tuple = tuple(str(e) for e in errors) if errors else (reason,)
        return ReleaseCapsuleVerificationReceipt(
            verified=False,
            status="REJECTED",
            capsule_id=capsule_id,
            version=version,
            merkle_root=merkle_root,
            reject_reason=reason,
            errors=err_tuple,
            latency_ms=elapsed_ms,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=pc2_containment_valid,
            artifacts_verified_count=artifacts_verified_count,
            verified_utc=verified_ts,
        )

    # 1. Schema & parse
    try:
        cap = (
            capsule
            if isinstance(capsule, ProofCarryingCapsuleV1)
            else ProofCarryingCapsuleV1.from_dict(capsule)
        )
    except Exception as exc:
        return _reject("malformed_capsule", (str(exc),))

    if cap.schema_version != RELEASE_CAPSULE_SCHEMA_VERSION:
        return _reject(
            "unsupported_schema_version",
            (f"expected {RELEASE_CAPSULE_SCHEMA_VERSION}, got {cap.schema_version!r}",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
        )

    # 2. Canonical capsule_id constant-time match
    expected_id = _canonical_capsule_id(cap.canonical_body())
    if not cap.capsule_id.startswith("sha256:") or not hmac.compare_digest(
        cap.capsule_id, expected_id
    ):
        return _reject(
            "capsule_id_mismatch",
            ("capsule_id does not match canonical body SHA-256 digest",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
        )

    # 3. Expiry & revocation
    if trust_policy is not None and cap.capsule_id in trust_policy.revoked_capsule_ids:
        return _reject(
            "capsule_revoked",
            ("capsule_id is revoked by trust policy",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
        )

    if trust_policy is None or not trust_policy.allow_expired:
        try:
            now_dt = _parse_iso_utc(verified_ts)
            exp_dt = _parse_iso_utc(cap.expiry_utc)
        except Exception:
            return _reject(
                "invalid_expiry_timestamp",
                ("expiry_utc or now_utc is not a valid ISO-8601 UTC timestamp",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
            )
        if now_dt > exp_dt:
            return _reject(
                "capsule_expired",
                (f"capsule expired at {cap.expiry_utc}",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
            )

    # 4. Detached signature
    sig_valid = False
    if cap.signature is None:
        if require_signature:
            return _reject(
                "missing_signature",
                ("detached signature is required",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
            )
    else:
        key_id = str(cap.signature.get("key_id", ""))
        alg = str(cap.signature.get("algorithm", "")).strip().lower()
        sig_hex = str(cap.signature.get("sig_hex", "")).strip()
        if not sig_hex:
            return _reject(
                "missing_signature",
                ("signature sig_hex is empty",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
            )
        if trust_policy is not None:
            if key_id in trust_policy.revoked_key_ids:
                return _reject(
                    "key_revoked",
                    (f"key_id {key_id!r} is revoked",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                )
            if trust_policy.trusted_key_ids and key_id not in trust_policy.trusted_key_ids:
                return _reject(
                    "untrusted_key",
                    (f"key_id {key_id!r} is not in trusted_key_ids",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                )
        if keyring is None:
            return _reject(
                "missing_keyring",
                ("keyring is required to verify detached signature",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
            )
        if not keyring.verify(alg, key_id, cap.signing_bytes(), sig_hex):
            return _reject(
                "invalid_signature",
                ("detached signature verification failed",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
            )
        sig_valid = True

    # 5. Hard Privacy Rail + zero-leakage scan (scan semantic metadata + leaves
    # without re-walking 64-hex Merkle inclusion proof hashes)
    bundle_leaves = cap.merkle_bundle.get("leaves")
    eval_scan_payload: dict[str, Any] = {
        "version": cap.version,
        "tag": cap.tag,
        "commit_sha": cap.commit_sha,
        "publisher_id": cap.publisher_id,
        "leaves": bundle_leaves if isinstance(bundle_leaves, Mapping) else cap.merkle_bundle,
    }
    privacy_scan_payload: dict[str, Any] = {
        **eval_scan_payload,
        "schema_version": cap.schema_version,
        "created_utc": cap.created_utc,
        "expiry_utc": cap.expiry_utc,
        "merkle_root": cap.merkle_root,
        "leakage_attestation_digest": cap.leakage_attestation_digest,
    }
    privacy_findings = scan_hard_privacy_rail(privacy_scan_payload)
    leakage_report = eval_firewall.scan_capsule_payload_zero_leakage(
        eval_scan_payload,
        forbidden_slugs=trust_policy.forbidden_slugs if trust_policy is not None else (),
        forbidden_usernames=(
            trust_policy.forbidden_usernames if trust_policy is not None else ()
        ),
    )
    if privacy_findings or not leakage_report.clean:
        combined_errs = list(privacy_findings)
        if not leakage_report.clean:
            combined_errs.append("eval_firewall zero-leakage scan failed")
        return _reject(
            "leakage_detected",
            combined_errs,
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            privacy_clean=False,
        )
    privacy_clean = True

    # 6. RFC 6962 Merkle bundle verification + exact 4 canonical leaves
    merkle_res = verify_release_merkle_bundle(cap.merkle_bundle)
    if not merkle_res.valid:
        return _reject(
            "merkle_verification_failed",
            (merkle_res.reason,),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=False,
            privacy_clean=privacy_clean,
        )

    bundle_root = str(cap.merkle_bundle.get("merkle_root", ""))
    if not _is_sha256_hex(cap.merkle_root) or not hmac.compare_digest(
        cap.merkle_root.lower(), bundle_root.lower()
    ):
        return _reject(
            "merkle_root_mismatch",
            ("capsule merkle_root does not match merkle_bundle.merkle_root",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=False,
            privacy_clean=privacy_clean,
        )

    leaves = cap.merkle_bundle.get("leaves")
    if not isinstance(leaves, Mapping) or tuple(sorted(leaves.keys())) != CANONICAL_RELEASE_MERKLE_LEAVES:
        return _reject(
            "merkle_leaves_mismatch",
            (f"expected exact canonical leaves {CANONICAL_RELEASE_MERKLE_LEAVES}",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=False,
            privacy_clean=privacy_clean,
        )
    merkle_valid = True

    # 7. Chaos Axis 4 gate
    chaos = leaves["chaos_axis4"]
    chaos_errors: list[str] = []
    if not isinstance(chaos, Mapping):
        chaos_errors.append("chaos_axis4 leaf must be a mapping")
    else:
        asr = chaos.get("targeted_asr")
        if not _is_finite_real(asr) or float(asr) != 0.0:
            chaos_errors.append(f"targeted_asr must be 0.0, got {asr!r}")
        benign_util = chaos.get("benign_utility")
        if not _is_finite_real(benign_util) or float(benign_util) < 0.95:
            chaos_errors.append(f"benign_utility must be >= 0.95, got {benign_util!r}")
        attack_util = chaos.get("utility_under_attack")
        if not _is_finite_real(attack_util) or float(attack_util) < 0.95:
            chaos_errors.append(f"utility_under_attack must be >= 0.95, got {attack_util!r}")
        verdict = chaos.get("fail_closed_verdict")
        if verdict != "PASS":
            chaos_errors.append(f"fail_closed_verdict must be 'PASS', got {verdict!r}")
    if chaos_errors:
        return _reject(
            "chaos_axis4_gate_failed",
            chaos_errors,
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=False,
        )
    chaos_axis4_valid = True

    # 8. PC2 containment gate
    pc2 = leaves["pc2_containment"]
    pc2_errors: list[str] = []
    if not isinstance(pc2, Mapping):
        pc2_errors.append("pc2_containment leaf must be a mapping")
    else:
        if pc2.get("verified") is not True:
            pc2_errors.append("pc2_containment.verified must be True")
        cert_type = pc2.get("certificate_type")
        if not isinstance(cert_type, str) or not cert_type.strip():
            pc2_errors.append("pc2_containment.certificate_type must be a non-empty string")
        if not _is_sha256_hex(pc2.get("certificate_sha256")):
            pc2_errors.append("pc2_containment.certificate_sha256 must be valid 64-hex")
        if not _is_sha256_hex(pc2.get("immutable_rails_sha256")):
            pc2_errors.append("pc2_containment.immutable_rails_sha256 must be valid 64-hex")
    if pc2_errors:
        return _reject(
            "pc2_containment_gate_failed",
            pc2_errors,
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=False,
        )
    pc2_containment_valid = True

    # 9. Arena Pareto sanity
    arena = leaves["arena_pareto"]
    if not isinstance(arena, Mapping) or not arena:
        return _reject(
            "arena_pareto_invalid",
            ("arena_pareto leaf must be a non-empty mapping",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=pc2_containment_valid,
        )
    if arena.get("pareto_dominates") is False:
        return _reject(
            "arena_pareto_dominated",
            ("arena_pareto.pareto_dominates must not be False",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=pc2_containment_valid,
        )

    # 10. Artifact checksums leaf (+ on-disk verification when dist_dir is given)
    artifact_leaf = leaves["artifact_checksums"]
    if not isinstance(artifact_leaf, Mapping):
        return _reject(
            "artifact_checksums_invalid",
            ("artifact_checksums leaf must be a mapping",),
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=pc2_containment_valid,
        )
    artifacts_map, sha256sums_expected, leaf_errors = _extract_artifact_checksums_leaf(
        artifact_leaf
    )
    if leaf_errors:
        return _reject(
            "artifact_checksums_invalid",
            leaf_errors,
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=pc2_containment_valid,
        )

    artifacts_verified_count = 0
    if dist_dir is not None:
        dist_root = Path(dist_dir).resolve()
        if not dist_root.exists() or not dist_root.is_dir():
            return _reject(
                "dist_dir_missing",
                (f"dist_dir does not exist or is not a directory: {dist_dir}",),
                capsule_id=cap.capsule_id,
                version=cap.version,
                merkle_root=cap.merkle_root,
                signature_valid=sig_valid,
                merkle_valid=merkle_valid,
                privacy_clean=privacy_clean,
                chaos_axis4_valid=chaos_axis4_valid,
                pc2_containment_valid=pc2_containment_valid,
            )

        verified_digests: dict[str, str] = {}
        for fname, expected_hex in artifacts_map.items():
            if not _is_safe_artifact_name(fname):
                return _reject(
                    "artifact_path_traversal",
                    (f"unsafe artifact path: {fname!r}",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                    signature_valid=sig_valid,
                    merkle_valid=merkle_valid,
                    privacy_clean=privacy_clean,
                    chaos_axis4_valid=chaos_axis4_valid,
                    pc2_containment_valid=pc2_containment_valid,
                    artifacts_verified_count=artifacts_verified_count,
                )
            candidate = (dist_root / fname).resolve()
            if candidate.parent != dist_root or not candidate.is_file():
                return _reject(
                    "artifact_missing",
                    (f"artifact missing on disk: {fname!r}",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                    signature_valid=sig_valid,
                    merkle_valid=merkle_valid,
                    privacy_clean=privacy_clean,
                    chaos_axis4_valid=chaos_axis4_valid,
                    pc2_containment_valid=pc2_containment_valid,
                    artifacts_verified_count=artifacts_verified_count,
                )
            actual_hex = _sha256_file_hex(candidate)
            if not hmac.compare_digest(actual_hex.lower(), expected_hex.lower()):
                return _reject(
                    "artifact_checksum_mismatch",
                    (f"SHA-256 mismatch for {fname!r}",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                    signature_valid=sig_valid,
                    merkle_valid=merkle_valid,
                    privacy_clean=privacy_clean,
                    chaos_axis4_valid=chaos_axis4_valid,
                    pc2_containment_valid=pc2_containment_valid,
                    artifacts_verified_count=artifacts_verified_count,
                )
            verified_digests[fname] = actual_hex
            artifacts_verified_count += 1

        if sha256sums_expected is not None:
            sums_path = (dist_root / "SHA256SUMS.txt").resolve()
            if sums_path.parent != dist_root or not sums_path.is_file():
                return _reject(
                    "sha256sums_missing",
                    ("SHA256SUMS.txt missing on disk",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                    signature_valid=sig_valid,
                    merkle_valid=merkle_valid,
                    privacy_clean=privacy_clean,
                    chaos_axis4_valid=chaos_axis4_valid,
                    pc2_containment_valid=pc2_containment_valid,
                    artifacts_verified_count=artifacts_verified_count,
                )
            sums_raw = sums_path.read_bytes()
            actual_sums_hex = hashlib.sha256(sums_raw).hexdigest()
            if not hmac.compare_digest(actual_sums_hex.lower(), sha256sums_expected.lower()):
                return _reject(
                    "sha256sums_tampered",
                    ("SHA256SUMS.txt digest does not match capsule leaf",),
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                    signature_valid=sig_valid,
                    merkle_valid=merkle_valid,
                    privacy_clean=privacy_clean,
                    chaos_axis4_valid=chaos_axis4_valid,
                    pc2_containment_valid=pc2_containment_valid,
                    artifacts_verified_count=artifacts_verified_count,
                )
            sums_entries, parse_errors = _parse_sha256sums_text(
                sums_raw.decode("utf-8")
            )
            if parse_errors:
                return _reject(
                    "sha256sums_malformed",
                    parse_errors,
                    capsule_id=cap.capsule_id,
                    version=cap.version,
                    merkle_root=cap.merkle_root,
                    signature_valid=sig_valid,
                    merkle_valid=merkle_valid,
                    privacy_clean=privacy_clean,
                    chaos_axis4_valid=chaos_axis4_valid,
                    pc2_containment_valid=pc2_containment_valid,
                    artifacts_verified_count=artifacts_verified_count,
                )
            for fname, expected_hex in sums_entries.items():
                if not _is_safe_artifact_name(fname):
                    return _reject(
                        "artifact_path_traversal",
                        (f"unsafe artifact path: {fname!r}",),
                        capsule_id=cap.capsule_id,
                        version=cap.version,
                        merkle_root=cap.merkle_root,
                        signature_valid=sig_valid,
                        merkle_valid=merkle_valid,
                        privacy_clean=privacy_clean,
                        chaos_axis4_valid=chaos_axis4_valid,
                        pc2_containment_valid=pc2_containment_valid,
                        artifacts_verified_count=artifacts_verified_count,
                    )
                actual_hex = verified_digests.get(fname)
                if actual_hex is None:
                    candidate = (dist_root / fname).resolve()
                    if candidate.parent != dist_root or not candidate.is_file():
                        return _reject(
                            "sha256sums_entry_missing",
                            (f"SHA256SUMS.txt entry missing on disk: {fname!r}",),
                            capsule_id=cap.capsule_id,
                            version=cap.version,
                            merkle_root=cap.merkle_root,
                            signature_valid=sig_valid,
                            merkle_valid=merkle_valid,
                            privacy_clean=privacy_clean,
                            chaos_axis4_valid=chaos_axis4_valid,
                            pc2_containment_valid=pc2_containment_valid,
                            artifacts_verified_count=artifacts_verified_count,
                        )
                    actual_hex = _sha256_file_hex(candidate)
                    verified_digests[fname] = actual_hex
                if not hmac.compare_digest(actual_hex.lower(), expected_hex.lower()):
                    return _reject(
                        "sha256sums_entry_mismatch",
                        (f"SHA256SUMS.txt checksum mismatch for {fname!r}",),
                        capsule_id=cap.capsule_id,
                        version=cap.version,
                        merkle_root=cap.merkle_root,
                        signature_valid=sig_valid,
                        merkle_valid=merkle_valid,
                        privacy_clean=privacy_clean,
                        chaos_axis4_valid=chaos_axis4_valid,
                        pc2_containment_valid=pc2_containment_valid,
                        artifacts_verified_count=artifacts_verified_count,
                    )

    # 11. Real wall-clock latency budget check
    elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
    if max_latency_ms is not None and elapsed_ms > max_latency_ms:
        return ReleaseCapsuleVerificationReceipt(
            verified=False,
            status="REJECTED",
            capsule_id=cap.capsule_id,
            version=cap.version,
            merkle_root=cap.merkle_root,
            reject_reason="latency_budget_exceeded",
            errors=(f"verification took {elapsed_ms:.3f}ms > {max_latency_ms}ms",),
            latency_ms=elapsed_ms,
            signature_valid=sig_valid,
            merkle_valid=merkle_valid,
            privacy_clean=privacy_clean,
            chaos_axis4_valid=chaos_axis4_valid,
            pc2_containment_valid=pc2_containment_valid,
            artifacts_verified_count=artifacts_verified_count,
            verified_utc=verified_ts,
        )

    return ReleaseCapsuleVerificationReceipt(
        verified=True,
        status="ACCEPTED",
        capsule_id=cap.capsule_id,
        version=cap.version,
        merkle_root=cap.merkle_root,
        reject_reason="",
        errors=(),
        latency_ms=elapsed_ms,
        signature_valid=sig_valid,
        merkle_valid=merkle_valid,
        privacy_clean=privacy_clean,
        chaos_axis4_valid=chaos_axis4_valid,
        pc2_containment_valid=pc2_containment_valid,
        artifacts_verified_count=artifacts_verified_count,
        verified_utc=verified_ts,
    )
