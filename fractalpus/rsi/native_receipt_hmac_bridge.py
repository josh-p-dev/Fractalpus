# cli-only-intentional: reason=pb6-2-receipt-hmac-s0-bridge-for-proof-receipt expiry=2027-06-30
"""Pure-Blood S0 canonical HMAC-SHA256 & receipt chain verification bridge.

Discovers the compiled ``receipt_hmac_s0`` native binary when available and falls
back honestly to a deterministic pure-stdlib Python implementation that matches
Blood S0 byte-for-byte when absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_RECEIPT_HMAC_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_RECEIPT_HMAC_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 30.0
_GENESIS_HASH = "0" * 64
_NON_FAILURE_FALLBACK_REASONS: frozenset[str] = frozenset(
    {"force_python", "disabled_by_env", "native_binary_not_found"}
)


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _elapsed_ms(t0_ns: int) -> float:
    return round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)


def _is_valid_sha256_hex(digest: str) -> bool:
    if len(digest) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in digest)


def _hash_node_hex(left_hex: str, right_hex: str) -> str | None:
    try:
        left_bytes = bytes.fromhex(left_hex)
        right_bytes = bytes.fromhex(right_hex)
    except ValueError:
        return None
    return hashlib.sha256(b"\x01" + left_bytes + right_bytes).hexdigest()


def _sha256_hex_python(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hmac_sha256_hex_python(key: str, message: str) -> str:
    return hmac.new(
        key.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _fail_chain_python(
    count: int,
    last_hash: str,
    seq: int,
    code: str,
    reason: str,
    *,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    return {
        "ok": True,
        "valid": False,
        "entry_count": count,
        "last_entry_hash": last_hash,
        "failure_seq": seq,
        "error_code": code,
        "reason": reason,
        "engine": "receipt_hmac_s0",
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": None,
        "parity_mismatch": None,
    }


def _verify_chain_python(
    jsonl: str,
    *,
    key: str,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    seq = 0
    prev_hash = _GENESIS_HASH

    for raw_line in jsonl.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "INVALID_JSON",
                "line is not valid JSON",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        if not isinstance(obj, dict):
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "INVALID_JSON",
                "line is not a JSON object",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        if not obj:
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "MISSING_FIELD",
                "empty JSON object in chain",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )

        line_seq = obj.get("seq")
        prev_entry_hash = obj.get("prev_entry_hash")
        leaf_hash = obj.get("leaf_hash")
        entry_hash = obj.get("entry_hash")
        if (
            not isinstance(line_seq, int)
            or isinstance(line_seq, bool)
            or not isinstance(prev_entry_hash, str)
            or not prev_entry_hash
            or not isinstance(leaf_hash, str)
            or not leaf_hash
            or not isinstance(entry_hash, str)
            or not entry_hash
        ):
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "MISSING_FIELD",
                "missing required chain field",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        if line_seq != seq:
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "SEQ_MISMATCH",
                "sequence number mismatch",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        if (
            not _is_valid_sha256_hex(prev_entry_hash)
            or not _is_valid_sha256_hex(leaf_hash)
            or not _is_valid_sha256_hex(entry_hash)
        ):
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "INVALID_HEX",
                "invalid sha256 hex digest",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        if not hmac.compare_digest(prev_entry_hash, prev_hash):
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "BROKEN_CHAIN_LINK",
                "prev_entry_hash does not match previous entry_hash",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        computed = _hash_node_hex(prev_entry_hash, leaf_hash)
        if computed is None:
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "INVALID_HEX",
                "failed to decode hex for node hash",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )
        if not hmac.compare_digest(entry_hash, computed):
            return _fail_chain_python(
                seq,
                prev_hash,
                seq,
                "HASH_MISMATCH",
                "entry_hash does not match SHA256(0x01 || prev || leaf)",
                fallback_reason=fallback_reason,
                t0_ns=t0_ns,
            )

        if key:
            claimed_hmac = obj.get("hmac_sha256")
            if not isinstance(claimed_hmac, str) or not claimed_hmac:
                return _fail_chain_python(
                    seq,
                    prev_hash,
                    seq,
                    "MISSING_HMAC",
                    "missing hmac_sha256 field for keyed verification",
                    fallback_reason=fallback_reason,
                    t0_ns=t0_ns,
                )
            if not _is_valid_sha256_hex(claimed_hmac):
                return _fail_chain_python(
                    seq,
                    prev_hash,
                    seq,
                    "INVALID_HMAC_HEX",
                    "invalid hmac_sha256 hex digest",
                    fallback_reason=fallback_reason,
                    t0_ns=t0_ns,
                )
            expected_hmac = _hmac_sha256_hex_python(key, entry_hash)
            if not hmac.compare_digest(claimed_hmac, expected_hmac):
                return _fail_chain_python(
                    seq,
                    prev_hash,
                    seq,
                    "HMAC_MISMATCH",
                    "hmac_sha256 does not match keyed entry_hash",
                    fallback_reason=fallback_reason,
                    t0_ns=t0_ns,
                )

        prev_hash = entry_hash
        seq += 1

    return {
        "ok": True,
        "valid": True,
        "entry_count": seq,
        "last_entry_hash": prev_hash,
        "failure_seq": -1,
        "error_code": "",
        "reason": "",
        "engine": "receipt_hmac_s0",
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": None,
        "parity_mismatch": None,
    }


def resolve_receipt_hmac_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``receipt_hmac_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("receipt_hmac_s0.exe", "receipt_hmac_s0")
        if sys.platform == "win32"
        else ("receipt_hmac_s0", "receipt_hmac_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "receipt_hmac_s0" / "target" / "release",
        Path("fractalpus-native") / "receipt_hmac_s0" / "build",
        Path("fractalpus-native") / "receipt_hmac_s0" / "target",
        Path("fractalpus-native") / "receipt_hmac_s0",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 3:
            search_roots.append(here.parents[2])
        cwd = Path.cwd().resolve()
        if cwd not in search_roots:
            search_roots.append(cwd)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                cand = root / rel_dir / name
                if cand.is_file():
                    return cand
    return None


def _invoke_native(
    binary: Path,
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    request_json = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}:{exc}"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_empty_stdout(rc={proc.returncode}):{err_snip}"

    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        if proc.returncode != 0:
            err_snip = (proc.stderr or raw_out).strip()[:200]
            return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"
        return None, f"native_invalid_json:{exc}"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    if parsed.get("ok") is False:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        return None, f"native_failed:{err_code}"

    # Note: verify_chain returns exit code 1 with ok=true, valid=false on chain failure.
    if proc.returncode != 0 and parsed.get("valid") is not False:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    return parsed, None


def _try_native_or_reason(
    payload: Mapping[str, Any],
    *,
    binary_path: str | Path | None,
    force_python: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    if force_python:
        return None, "force_python"
    if _env_disabled():
        return None, "disabled_by_env"
    binary = resolve_receipt_hmac_s0_binary(binary_path=binary_path)
    if binary is None:
        return None, "native_binary_not_found"
    return _invoke_native(binary, payload)


def _should_fail_closed(fallback_reason: str | None, *, fail_closed: bool) -> bool:
    return (
        fail_closed
        and fallback_reason is not None
        and fallback_reason not in _NON_FAILURE_FALLBACK_REASONS
    )


def _fail_closed_response(
    fallback_reason: str,
    *,
    t0_ns: int,
    include_valid: bool = False,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": False,
        "error_code": "NATIVE_FAILURE",
        "engine": "receipt_hmac_s0",
        "backend": "native_blood_s0_failed",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": False,
        "parity_mismatch": None,
    }
    if include_valid:
        res["valid"] = False
    return res


def digest_text(
    text: str,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Compute SHA-256 hex digest using Blood S0 when available."""
    t0_ns = time.perf_counter_ns()
    native_res, fallback_reason = _try_native_or_reason(
        {"op": "digest", "text": text},
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None and isinstance(native_res.get("sha256"), str):
        native_digest = native_res["sha256"]
        parity_ok: bool | None = None
        if verify_parity:
            py_digest = _sha256_hex_python(text)
            if native_digest != py_digest:
                return {
                    "ok": False,
                    "error_code": "PARITY_MISMATCH",
                    "sha256": native_digest,
                    "engine": "receipt_hmac_s0",
                    "backend": "native_blood_s0",
                    "used_native": True,
                    "fallback_reason": "parity_mismatch",
                    "elapsed_ms": _elapsed_ms(t0_ns),
                    "parity_ok": False,
                    "parity_mismatch": {
                        "field": "sha256",
                        "native": native_digest,
                        "python": py_digest,
                    },
                }
            parity_ok = True
        return {
            "ok": True,
            "sha256": native_digest,
            "engine": "receipt_hmac_s0",
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "parity_ok": parity_ok,
            "parity_mismatch": None,
        }

    if native_res is not None:
        fallback_reason = "native_missing_required_fields"

    if _should_fail_closed(fallback_reason, fail_closed=fail_closed):
        return _fail_closed_response(str(fallback_reason), t0_ns=t0_ns)

    return {
        "ok": True,
        "sha256": _sha256_hex_python(text),
        "engine": "receipt_hmac_s0",
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": None,
        "parity_mismatch": None,
    }


def hmac_sha256_text(
    key: str,
    message: str,
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Compute HMAC-SHA256 hex digest using Blood S0 when available."""
    t0_ns = time.perf_counter_ns()
    native_res, fallback_reason = _try_native_or_reason(
        {"op": "hmac_sha256", "key": key, "message": message},
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None and isinstance(native_res.get("hmac_sha256"), str):
        native_hmac = native_res["hmac_sha256"]
        parity_ok: bool | None = None
        if verify_parity:
            py_hmac = _hmac_sha256_hex_python(key, message)
            if native_hmac != py_hmac:
                return {
                    "ok": False,
                    "error_code": "PARITY_MISMATCH",
                    "hmac_sha256": native_hmac,
                    "engine": "receipt_hmac_s0",
                    "backend": "native_blood_s0",
                    "used_native": True,
                    "fallback_reason": "parity_mismatch",
                    "elapsed_ms": _elapsed_ms(t0_ns),
                    "parity_ok": False,
                    "parity_mismatch": {
                        "field": "hmac_sha256",
                        "native": native_hmac,
                        "python": py_hmac,
                    },
                }
            parity_ok = True
        return {
            "ok": True,
            "hmac_sha256": native_hmac,
            "engine": "receipt_hmac_s0",
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "parity_ok": parity_ok,
            "parity_mismatch": None,
        }

    if native_res is not None:
        fallback_reason = "native_missing_required_fields"

    if _should_fail_closed(fallback_reason, fail_closed=fail_closed):
        return _fail_closed_response(str(fallback_reason), t0_ns=t0_ns)

    return {
        "ok": True,
        "hmac_sha256": _hmac_sha256_hex_python(key, message),
        "engine": "receipt_hmac_s0",
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": None,
        "parity_mismatch": None,
    }


def verify_receipt_chain(
    jsonl: str,
    *,
    key: str = "",
    binary_path: str | Path | None = None,
    force_python: bool = False,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Verify a JSONL receipt hash chain (and optional keyed HMAC-SHA256)."""
    t0_ns = time.perf_counter_ns()
    native_res, fallback_reason = _try_native_or_reason(
        {"op": "verify_chain", "jsonl": jsonl, "key": key},
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None and isinstance(native_res.get("valid"), bool):
        native_fields = {
            "valid": bool(native_res["valid"]),
            "entry_count": int(native_res.get("entry_count", 0)),
            "last_entry_hash": str(native_res.get("last_entry_hash", _GENESIS_HASH)),
            "failure_seq": int(native_res.get("failure_seq", -1)),
            "error_code": str(native_res.get("error_code", "")),
        }
        parity_ok: bool | None = None
        if verify_parity:
            py_res = _verify_chain_python(
                jsonl,
                key=key,
                fallback_reason=None,
                t0_ns=t0_ns,
            )
            diffs: dict[str, dict[str, Any]] = {}
            for field in (
                "valid",
                "entry_count",
                "last_entry_hash",
                "failure_seq",
                "error_code",
            ):
                if native_fields[field] != py_res[field]:
                    diffs[field] = {
                        "native": native_fields[field],
                        "python": py_res[field],
                    }
            if diffs:
                return {
                    "ok": False,
                    "valid": False,
                    "entry_count": native_fields["entry_count"],
                    "last_entry_hash": native_fields["last_entry_hash"],
                    "failure_seq": native_fields["failure_seq"],
                    "error_code": "PARITY_MISMATCH",
                    "reason": str(native_res.get("reason", "")),
                    "engine": "receipt_hmac_s0",
                    "backend": "native_blood_s0",
                    "used_native": True,
                    "fallback_reason": "parity_mismatch",
                    "elapsed_ms": _elapsed_ms(t0_ns),
                    "parity_ok": False,
                    "parity_mismatch": diffs,
                }
            parity_ok = True
        return {
            "ok": True,
            "valid": native_fields["valid"],
            "entry_count": native_fields["entry_count"],
            "last_entry_hash": native_fields["last_entry_hash"],
            "failure_seq": native_fields["failure_seq"],
            "error_code": native_fields["error_code"],
            "reason": str(native_res.get("reason", "")),
            "engine": "receipt_hmac_s0",
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "parity_ok": parity_ok,
            "parity_mismatch": None,
        }

    if native_res is not None:
        fallback_reason = "native_missing_required_fields"

    if _should_fail_closed(fallback_reason, fail_closed=fail_closed):
        return _fail_closed_response(
            str(fallback_reason),
            t0_ns=t0_ns,
            include_valid=True,
        )

    return _verify_chain_python(
        jsonl,
        key=key,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


__all__ = [
    "digest_text",
    "hmac_sha256_text",
    "resolve_receipt_hmac_s0_binary",
    "verify_receipt_chain",
]
