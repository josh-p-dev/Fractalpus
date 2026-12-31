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
    "SMARTSCRIPT_VERIFY_S0_DISABLE_ENV",
    "SMARTSCRIPT_VERIFY_S0_ENV_VAR",
    "canonicalize_smartscript_v2_pack",
    "resolve_smartscript_verify_s0_binary",
    "verify_smartscript_v2_file",
    "verify_smartscript_v2_pack",
]

SMARTSCRIPT_VERIFY_S0_ENV_VAR = "FRACTALPUS_SMARTSCRIPT_VERIFY_S0_BIN"
SMARTSCRIPT_VERIFY_S0_DISABLE_ENV = "FRACTALPUS_SMARTSCRIPT_VERIFY_S0_DISABLE"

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
                return _make_receipt(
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
        return _make_receipt(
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
