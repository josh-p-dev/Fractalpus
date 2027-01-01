"""Bridge to the native Blood S0 ``smartscript_verify_s0`` SHA-256 verifier.

Pure Python 3.10+ stdlib with deterministic pure-Python parity fallback.
Every subprocess invocation uses ``windows_silent_subprocess_kwargs()`` to avoid
console window flashes on Windows.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "SMARTSCRIPT_SEAL_S0_DISABLE_ENV",
    "SMARTSCRIPT_SEAL_S0_ENV_VAR",
    "SMARTSCRIPT_VERIFY_S0_DISABLE_ENV",
    "SMARTSCRIPT_VERIFY_S0_ENV_VAR",
    "canonicalize_smartscript_v2_pack",
    "check_smartscript_seal_expiry",
    "reference_check_seal_expiry",
    "resolve_smartscript_seal_s0_binary",
    "resolve_smartscript_verify_s0_binary",
    "verify_smartscript_v2_file",
    "verify_smartscript_v2_pack",
]

SMARTSCRIPT_VERIFY_S0_ENV_VAR = "FRACTALPUS_SMARTSCRIPT_VERIFY_S0_BIN"
SMARTSCRIPT_VERIFY_S0_DISABLE_ENV = "FRACTALPUS_SMARTSCRIPT_VERIFY_S0_DISABLE"
SMARTSCRIPT_SEAL_S0_ENV_VAR = "FRACTALPUS_SMARTSCRIPT_SEAL_S0_BIN"
SMARTSCRIPT_SEAL_S0_DISABLE_ENV = "FRACTALPUS_SMARTSCRIPT_SEAL_S0_DISABLE"

_DEFAULT_SEAL_EXPIRY_SCHEMA = "smartscript.seal.expiry.v1"
_SEAL_PARITY_FIELDS = (
    "ok",
    "valid",
    "expired",
    "tampered",
    "remaining_secs",
    "reason_code",
    "sha256",
)

_HEX_LOWER = frozenset("0123456789abcdef")
_REQUIRED_SCHEMA_VERSION = "smartscript.v2"
_ID_FIELDS = ("id", "pack_id", "name", "skill_id")
_NATIVE_TIMEOUT_SECONDS = 5.0


def resolve_smartscript_verify_s0_binary(
    binary_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve the native ``smartscript_verify_s0`` executable if available."""
    if binary_path is not None:
        candidate = Path(binary_path)
        if candidate.is_file():
            return candidate
        return None

    env_val = os.environ.get(SMARTSCRIPT_VERIFY_S0_ENV_VAR, "").strip()
    if env_val:
        candidate = Path(env_val)
        if candidate.is_file():
            return candidate

    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    crate_root = root / "fractalpus-native" / "smartscript_verify_s0"
    exe_names = (
        ("smartscript_verify_s0.exe", "smartscript_verify_s0")
        if os.name == "nt"
        else ("smartscript_verify_s0", "smartscript_verify_s0.exe")
    )
    for rel_dir in (Path("target") / "release", Path("build"), Path("target"), Path(".")):
        for exe_name in exe_names:
            candidate = crate_root / rel_dir / exe_name
            if candidate.is_file():
                return candidate
    return None


def resolve_smartscript_seal_s0_binary(
    binary_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve the native ``smartscript_seal_s0`` executable if available."""
    if binary_path is not None:
        candidate = Path(binary_path)
        if candidate.is_file():
            return candidate
        return None

    env_val = os.environ.get(SMARTSCRIPT_SEAL_S0_ENV_VAR, "").strip()
    if env_val:
        candidate = Path(env_val)
        if candidate.is_file():
            return candidate

    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    crate_root = root / "fractalpus-native" / "smartscript_seal_s0"
    exe_names = (
        ("smartscript_seal_s0.exe", "smartscript_seal_s0")
        if os.name == "nt"
        else ("smartscript_seal_s0", "smartscript_seal_s0.exe")
    )
    for rel_dir in (Path("target") / "release", Path("build"), Path("target"), Path(".")):
        for exe_name in exe_names:
            candidate = crate_root / rel_dir / exe_name
            if candidate.is_file():
                return candidate
    return None


def reference_check_seal_expiry(request: Mapping[str, Any]) -> dict[str, Any]:
    """Pure-Python reference matching ``seal_expiry_check.blood`` check order exactly."""
    schema_version = str(request.get("schema_version") or _DEFAULT_SEAL_EXPIRY_SCHEMA)
    pack_id = str(request.get("pack_id", ""))
    canonical_payload = str(request.get("canonical_payload", ""))
    expected_sha256 = str(request.get("expected_sha256", ""))
    issued_at_epoch = int(request.get("issued_at_epoch", 0))
    expires_at_epoch = int(request.get("expires_at_epoch", 0))
    now_epoch = int(request.get("now_epoch", 0))
    max_skew_secs = int(request.get("max_skew_secs", 0))
    max_ttl_secs = int(request.get("max_ttl_secs", 0))

    def _resp(
        *,
        ok: bool,
        valid: bool,
        expired: bool,
        tampered: bool,
        remaining_secs: int,
        sha256: str,
        reason_code: str,
        error: str,
    ) -> dict[str, Any]:
        return {
            "schema_version": schema_version,
            "ok": ok,
            "backend": "python_reference",
            "action": "check-expiry",
            "pack_id": pack_id,
            "sha256": sha256,
            "valid": valid,
            "expired": expired,
            "tampered": tampered,
            "remaining_secs": remaining_secs,
            "reason_code": reason_code,
            "error": error,
        }

    if not canonical_payload:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256="",
            reason_code="EMPTY_PAYLOAD",
            error="canonical_payload must not be empty",
        )

    if not expected_sha256:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=True,
            remaining_secs=0,
            sha256="",
            reason_code="MISSING_DIGEST",
            error="expected_sha256 is required",
        )

    if not _is_lower_hex_sha256(expected_sha256):
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=True,
            remaining_secs=0,
            sha256="",
            reason_code="MALFORMED_DIGEST",
            error="expected_sha256 must be 64 lowercase hex characters",
        )

    actual = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=True,
            remaining_secs=0,
            sha256=actual,
            reason_code="DIGEST_MISMATCH",
            error="computed sha256 does not match expected_sha256",
        )

    if expires_at_epoch == 0 or issued_at_epoch == 0:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="MISSING_TIMESTAMP",
            error="issued_at_epoch and expires_at_epoch must be non-zero",
        )

    if expires_at_epoch <= issued_at_epoch:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="INVALID_WINDOW",
            error="expires_at_epoch must be greater than issued_at_epoch",
        )

    if max_ttl_secs > 0 and (expires_at_epoch - issued_at_epoch) > max_ttl_secs:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="TTL_EXCEEDED",
            error="seal validity window exceeds max_ttl_secs",
        )

    if issued_at_epoch > now_epoch and (issued_at_epoch - now_epoch) > max_skew_secs:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="NOT_YET_VALID",
            error="seal is not yet valid within max_skew_secs",
        )

    if now_epoch >= expires_at_epoch:
        return _resp(
            ok=False,
            valid=False,
            expired=True,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="SEAL_EXPIRED",
            error="seal has expired",
        )

    return _resp(
        ok=True,
        valid=True,
        expired=False,
        tampered=False,
        remaining_secs=expires_at_epoch - now_epoch,
        sha256=actual,
        reason_code="SEAL_VALID",
        error="",
    )


def _invoke_native_seal_expiry(
    binary: Path,
    request: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Invoke ``smartscript_seal_s0 check-expiry`` via stdin JSON."""
    try:
        proc = subprocess.run(
            [str(binary), "check-expiry"],
            input=json.dumps(request, separators=(",", ":"), ensure_ascii=True),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=_NATIVE_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, "exec_error"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None, "malformed_output"
    try:
        parsed = json.loads(raw_out)
    except (json.JSONDecodeError, ValueError):
        return None, "malformed_output"
    if not isinstance(parsed, dict):
        return None, "malformed_output"

    required_bools = ("ok", "valid", "expired", "tampered")
    if not all(isinstance(parsed.get(k), bool) for k in required_bools):
        return None, "malformed_output"
    if not isinstance(parsed.get("reason_code"), str) or not parsed.get("reason_code"):
        return None, "malformed_output"
    if not isinstance(parsed.get("sha256"), str):
        return None, "malformed_output"
    if not isinstance(parsed.get("remaining_secs"), int) or isinstance(
        parsed.get("remaining_secs"), bool
    ):
        return None, "malformed_output"
    if proc.returncode != 0 and (parsed["ok"] or parsed["valid"]):
        return None, "malformed_output"
    return parsed, "ok"


def _make_seal_expiry_receipt(
    *,
    ok: bool,
    valid: bool,
    expired: bool,
    tampered: bool,
    remaining_secs: int,
    reason_code: str,
    error: str,
    sha256: str,
    pack_id: str,
    backend: str,
    used_native: bool,
    fallback_reason: str,
    parity_ok: bool,
    parity_mismatches: list[str],
    started_at: float,
) -> dict[str, Any]:
    elapsed_s = time.perf_counter() - started_at
    return {
        "ok": ok,
        "valid": valid,
        "expired": expired,
        "tampered": tampered,
        "remaining_secs": remaining_secs,
        "reason_code": reason_code,
        "error": error,
        "sha256": sha256,
        "pack_id": pack_id,
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "parity_ok": parity_ok,
        "parity_mismatches": list(parity_mismatches),
        "elapsed_ms": round(elapsed_s * 1000.0, 3),
        "elapsed_us": round(elapsed_s * 1_000_000.0, 1),
    }


def check_smartscript_seal_expiry(
    pack_id: str,
    canonical_payload: str,
    expected_sha256: str,
    *,
    issued_at_epoch: int,
    expires_at_epoch: int,
    now_epoch: int | None = None,
    max_skew_secs: int = 0,
    max_ttl_secs: int = 0,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Check SmartScript seal expiry via native ``smartscript_seal_s0`` with parity check.

    Fails closed on parity mismatch, malformed native output, or invalid timestamps.
    """
    started_at = time.perf_counter()
    effective_now = int(time.time()) if now_epoch is None else int(now_epoch)
    request: dict[str, Any] = {
        "schema_version": _DEFAULT_SEAL_EXPIRY_SCHEMA,
        "pack_id": str(pack_id),
        "canonical_payload": str(canonical_payload),
        "expected_sha256": str(expected_sha256),
        "issued_at_epoch": max(0, int(issued_at_epoch)),
        "expires_at_epoch": max(0, int(expires_at_epoch)),
        "now_epoch": max(0, effective_now),
        "max_skew_secs": max(0, int(max_skew_secs)),
        "max_ttl_secs": max(0, int(max_ttl_secs)),
    }
    ref_res = reference_check_seal_expiry(request)

    fallback_reason = ""
    disabled = os.environ.get(SMARTSCRIPT_SEAL_S0_DISABLE_ENV, "").strip() == "1"
    if not prefer_native:
        fallback_reason = "prefer_native_false"
    elif disabled:
        fallback_reason = "native_disabled"
    else:
        binary = resolve_smartscript_seal_s0_binary(native_bin)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, status = _invoke_native_seal_expiry(binary, request)
            if status == "ok" and native_res is not None:
                mismatches = [
                    f"{field}: native={native_res.get(field)!r} ref={ref_res.get(field)!r}"
                    for field in _SEAL_PARITY_FIELDS
                    if native_res.get(field) != ref_res.get(field)
                ]
                if mismatches:
                    return _make_seal_expiry_receipt(
                        ok=False,
                        valid=False,
                        expired=bool(ref_res["expired"]),
                        tampered=bool(ref_res["tampered"]),
                        remaining_secs=0,
                        reason_code="PARITY_MISMATCH",
                        error=f"native/reference parity mismatch: {'; '.join(mismatches)}",
                        sha256=str(native_res.get("sha256", "")),
                        pack_id=str(native_res.get("pack_id", pack_id)),
                        backend="blood_native",
                        used_native=True,
                        fallback_reason="",
                        parity_ok=False,
                        parity_mismatches=mismatches,
                        started_at=started_at,
                    )
                return _make_seal_expiry_receipt(
                    ok=bool(native_res["ok"]),
                    valid=bool(native_res["valid"]),
                    expired=bool(native_res["expired"]),
                    tampered=bool(native_res["tampered"]),
                    remaining_secs=int(native_res["remaining_secs"]),
                    reason_code=str(native_res["reason_code"]),
                    error=str(native_res.get("error", "")),
                    sha256=str(native_res["sha256"]),
                    pack_id=str(native_res.get("pack_id", pack_id)),
                    backend="blood_native",
                    used_native=True,
                    fallback_reason="",
                    parity_ok=True,
                    parity_mismatches=[],
                    started_at=started_at,
                )
            if status == "malformed_output":
                return _make_seal_expiry_receipt(
                    ok=False,
                    valid=False,
                    expired=False,
                    tampered=False,
                    remaining_secs=0,
                    reason_code="MALFORMED_NATIVE_OUTPUT",
                    error="smartscript_seal_s0 returned malformed output",
                    sha256="",
                    pack_id=str(pack_id),
                    backend="blood_native",
                    used_native=True,
                    fallback_reason="malformed_native_output",
                    parity_ok=False,
                    parity_mismatches=["malformed_native_output"],
                    started_at=started_at,
                )
            fallback_reason = "native_exec_error"

    return _make_seal_expiry_receipt(
        ok=bool(ref_res["ok"]),
        valid=bool(ref_res["valid"]),
        expired=bool(ref_res["expired"]),
        tampered=bool(ref_res["tampered"]),
        remaining_secs=int(ref_res["remaining_secs"]),
        reason_code=str(ref_res["reason_code"]),
        error=str(ref_res["error"]),
        sha256=str(ref_res["sha256"]),
        pack_id=str(ref_res["pack_id"]),
        backend="python_fallback",
        used_native=False,
        fallback_reason=fallback_reason,
        parity_ok=True,
        parity_mismatches=[],
        started_at=started_at,
    )


def canonicalize_smartscript_v2_pack(pack: Mapping[str, Any]) -> str:
    """Return deterministic canonical JSON excluding ``seal_sha256`` and ``sha256``."""
    payload = dict(pack)
    payload.pop("seal_sha256", None)
    payload.pop("sha256", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _extract_pack_id(pack: Mapping[str, Any]) -> str:
    for key in _ID_FIELDS:
        val = pack.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _has_non_empty_steps_or_nodes(pack: Mapping[str, Any]) -> bool:
    for key in ("steps", "nodes"):
        val = pack.get(key)
        if isinstance(val, (list, tuple)) and len(val) > 0:
            return True
    return False


def _is_lower_hex_sha256(value: str) -> bool:
    return len(value) == 64 and all(ch in _HEX_LOWER for ch in value)


def _validate_v2_schema(pack: Mapping[str, Any]) -> tuple[str, bool, list[str]]:
    errors: list[str] = []
    schema_version = pack.get("schema_version")
    if schema_version != _REQUIRED_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {_REQUIRED_SCHEMA_VERSION!r}, got {schema_version!r}"
        )
    pack_id = _extract_pack_id(pack)
    if not pack_id:
        errors.append("missing non-empty pack identifier (id/pack_id/name/skill_id)")
    has_steps_or_nodes = _has_non_empty_steps_or_nodes(pack)
    if not has_steps_or_nodes:
        errors.append("missing non-empty steps or nodes")
    return pack_id, has_steps_or_nodes, errors


def _make_receipt(
    *,
    ok: bool,
    verified: bool,
    backend: str,
    used_native: bool,
    fallback_reason: str,
    pack_id: str,
    reason: str,
    expected_sha256: str,
    actual_sha256: str,
    schema_errors: list[str],
    started_at: float,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "verified": verified,
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "pack_id": pack_id,
        "reason": reason,
        "expected_sha256": expected_sha256,
        "actual_sha256": actual_sha256,
        "schema_errors": list(schema_errors),
        "elapsed_ms": round((time.perf_counter() - started_at) * 1000.0, 3),
    }


def _invoke_native_verify(
    binary: Path,
    request: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Invoke ``smartscript_verify_s0`` via stdin JSON.

    Returns ``(parsed_dict_or_none, status_tag)`` where ``status_tag`` is:
    - ``"ok"`` when a valid JSON object was parsed
    - ``"malformed_output"`` when the binary ran but returned invalid/incomplete output
    - ``"exec_error"`` when the binary could not be launched or timed out
    """
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(request, separators=(",", ":"), ensure_ascii=True),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=_NATIVE_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, "exec_error"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None, "malformed_output"
    try:
        parsed = json.loads(raw_out)
    except (json.JSONDecodeError, ValueError):
        return None, "malformed_output"
    if not isinstance(parsed, dict):
        return None, "malformed_output"

    required_bools = ("ok", "verified")
    if not all(isinstance(parsed.get(k), bool) for k in required_bools):
        return None, "malformed_output"
    if not isinstance(parsed.get("reason"), str) or not parsed.get("reason"):
        return None, "malformed_output"
    if not isinstance(parsed.get("actual_sha256"), str):
        return None, "malformed_output"
    if not isinstance(parsed.get("schema_errors"), list):
        return None, "malformed_output"
    # Fail closed if the process exited non-zero but claimed ok=True or verified=True.
    if proc.returncode != 0 and (parsed["ok"] or parsed["verified"]):
        return None, "malformed_output"
    return parsed, "ok"


def verify_smartscript_v2_pack(
    pack: Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
    now_epoch: int | None = None,
    max_skew_secs: int = 0,
    max_ttl_secs: int = 0,
    seal_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Verify a SmartScript v2 pack manifest's schema and canonical SHA-256 seal.

    Fails closed on non-mapping inputs, schema drift, missing/malformed digests,
    SHA-256 mismatch, or malformed native binary output.
    """
    started_at = time.perf_counter()

    if not isinstance(pack, Mapping):
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason="non_mapping_input",
            pack_id="",
            reason="INVALID_JSON",
            expected_sha256="",
            actual_sha256="",
            schema_errors=["pack must be a JSON object"],
            started_at=started_at,
        )

    pack_id, has_steps_or_nodes, schema_errors = _validate_v2_schema(pack)
    raw_expected = expected_sha256 if expected_sha256 is not None else pack.get("seal_sha256")
    expected_str = raw_expected if isinstance(raw_expected, str) else ""
    schema_version_str = (
        pack.get("schema_version") if isinstance(pack.get("schema_version"), str) else ""
    )

    try:
        canonical_payload = canonicalize_smartscript_v2_pack(pack)
    except (TypeError, ValueError) as exc:
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason="canonicalize_error",
            pack_id=pack_id,
            reason="INVALID_JSON",
            expected_sha256=expected_str,
            actual_sha256="",
            schema_errors=[f"failed to serialize canonical payload: {exc}"],
            started_at=started_at,
        )

    fallback_reason = ""
    disabled = os.environ.get(SMARTSCRIPT_VERIFY_S0_DISABLE_ENV, "").strip() == "1"
    if not prefer_native:
        fallback_reason = "prefer_native_false"
    elif disabled:
        fallback_reason = "native_disabled"
    else:
        binary = resolve_smartscript_verify_s0_binary(native_bin)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            request = {
                "op": "verify_pack",
                "schema_version": schema_version_str,
                "pack_id": pack_id,
                "has_steps_or_nodes": has_steps_or_nodes,
                "canonical_payload": canonical_payload,
                "expected_sha256": expected_str,
            }
            native_res, status = _invoke_native_verify(binary, request)
            if status == "ok" and native_res is not None:
                native_schema_errors = [str(e) for e in native_res["schema_errors"]]
                is_verified = (
                    bool(native_res["ok"] and native_res["verified"])
                    and not schema_errors
                    and not native_schema_errors
                )
                receipt = _make_receipt(
                    ok=is_verified,
                    verified=is_verified,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    pack_id=str(native_res.get("pack_id", pack_id)),
                    reason=str(native_res["reason"]),
                    expected_sha256=str(native_res.get("expected_sha256", expected_str)),
                    actual_sha256=str(native_res["actual_sha256"]),
                    schema_errors=native_schema_errors or list(schema_errors),
                    started_at=started_at,
                )
                return _maybe_attach_seal_expiry(
                    receipt=receipt,
                    pack=pack,
                    canonical_payload=canonical_payload,
                    now_epoch=now_epoch,
                    max_skew_secs=max_skew_secs,
                    max_ttl_secs=max_ttl_secs,
                    prefer_native=prefer_native,
                    seal_bin=seal_bin,
                )
            if status == "malformed_output":
                return _make_receipt(
                    ok=False,
                    verified=False,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="malformed_native_output",
                    pack_id=pack_id,
                    reason="INVALID_JSON",
                    expected_sha256=expected_str,
                    actual_sha256="",
                    schema_errors=["smartscript_verify_s0 returned malformed output"],
                    started_at=started_at,
                )
            fallback_reason = "native_exec_error"

    # Pure-Python deterministic reference parity fallback.
    # Priority: INVALID_JSON -> SCHEMA_INVALID -> MISSING_DIGEST -> MALFORMED_DIGEST -> SHA256_MISMATCH
    actual_sha256 = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

    if schema_errors:
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason=fallback_reason,
            pack_id=pack_id,
            reason="SCHEMA_INVALID",
            expected_sha256=expected_str,
            actual_sha256=actual_sha256,
            schema_errors=schema_errors,
            started_at=started_at,
        )

    if not expected_str:
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason=fallback_reason,
            pack_id=pack_id,
            reason="MISSING_DIGEST",
            expected_sha256=expected_str,
            actual_sha256=actual_sha256,
            schema_errors=[],
            started_at=started_at,
        )

    if not _is_lower_hex_sha256(expected_str):
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason=fallback_reason,
            pack_id=pack_id,
            reason="MALFORMED_DIGEST",
            expected_sha256=expected_str,
            actual_sha256=actual_sha256,
            schema_errors=[],
            started_at=started_at,
        )

    if hmac.compare_digest(actual_sha256, expected_str):
        receipt = _make_receipt(
            ok=True,
            verified=True,
            backend="python_fallback",
            used_native=False,
            fallback_reason=fallback_reason,
            pack_id=pack_id,
            reason="verified",
            expected_sha256=expected_str,
            actual_sha256=actual_sha256,
            schema_errors=[],
            started_at=started_at,
        )
        return _maybe_attach_seal_expiry(
            receipt=receipt,
            pack=pack,
            canonical_payload=canonical_payload,
            now_epoch=now_epoch,
            max_skew_secs=max_skew_secs,
            max_ttl_secs=max_ttl_secs,
            prefer_native=prefer_native,
            seal_bin=seal_bin,
        )

    return _make_receipt(
        ok=False,
        verified=False,
        backend="python_fallback",
        used_native=False,
        fallback_reason=fallback_reason,
        pack_id=pack_id,
        reason="SHA256_MISMATCH",
        expected_sha256=expected_str,
        actual_sha256=actual_sha256,
        schema_errors=[],
        started_at=started_at,
    )


def _maybe_attach_seal_expiry(
    *,
    receipt: dict[str, Any],
    pack: Mapping[str, Any],
    canonical_payload: str,
    now_epoch: int | None,
    max_skew_secs: int,
    max_ttl_secs: int,
    prefer_native: bool,
    seal_bin: Path | str | None,
) -> dict[str, Any]:
    if not (receipt.get("ok") and receipt.get("verified")):
        return receipt
    has_issued = "issued_at_epoch" in pack and pack.get("issued_at_epoch") is not None
    has_expires = "expires_at_epoch" in pack and pack.get("expires_at_epoch") is not None
    if not (has_issued or has_expires):
        return receipt

    issued_val = pack.get("issued_at_epoch")
    expires_val = pack.get("expires_at_epoch")
    expiry_res = check_smartscript_seal_expiry(
        pack_id=str(receipt.get("pack_id", "")),
        canonical_payload=canonical_payload,
        expected_sha256=str(receipt.get("expected_sha256", "")),
        issued_at_epoch=int(issued_val) if issued_val is not None else 0,
        expires_at_epoch=int(expires_val) if expires_val is not None else 0,
        now_epoch=now_epoch,
        max_skew_secs=max_skew_secs,
        max_ttl_secs=max_ttl_secs,
        prefer_native=prefer_native,
        native_bin=seal_bin,
    )
    receipt["seal_expiry"] = expiry_res
    receipt["parity_ok"] = bool(expiry_res["parity_ok"])
    if not (expiry_res["ok"] and expiry_res["valid"]):
        receipt["ok"] = False
        receipt["verified"] = False
        receipt["reason"] = str(expiry_res["reason_code"])
    return receipt


def verify_smartscript_v2_file(
    path: Path | str,
    expected_sha256: str | None = None,
    *,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Load a BOM-tolerant UTF-8 JSON file and verify it as a SmartScript v2 pack."""
    started_at = time.perf_counter()
    target = Path(path)
    expected_str = expected_sha256 if isinstance(expected_sha256, str) else ""
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason="file_read_error",
            pack_id="",
            reason="INVALID_JSON",
            expected_sha256=expected_str,
            actual_sha256="",
            schema_errors=[f"failed to read pack file: {exc}"],
            started_at=started_at,
        )

    try:
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason="json_parse_error",
            pack_id="",
            reason="INVALID_JSON",
            expected_sha256=expected_str,
            actual_sha256="",
            schema_errors=[f"malformed JSON: {exc}"],
            started_at=started_at,
        )

    if not isinstance(parsed, dict):
        return _make_receipt(
            ok=False,
            verified=False,
            backend="python_fallback",
            used_native=False,
            fallback_reason="non_object_json",
            pack_id="",
            reason="INVALID_JSON",
            expected_sha256=expected_str,
            actual_sha256="",
            schema_errors=["SmartScript v2 pack file must contain a JSON object"],
            started_at=started_at,
        )

    return verify_smartscript_v2_pack(
        parsed,
        expected_sha256=expected_sha256,
        prefer_native=prefer_native,
        native_bin=native_bin,
    )
