"""Native Pure-Blood S0 bus envelope & directory-card lint bridge with Python fallback.

Discovers the compiled ``bus_envelope_lint_s0`` native binary when available and
falls back honestly to a deterministic pure-stdlib Python implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_BUS_ENVELOPE_LINT_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_BUS_ENVELOPE_LINT_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

_VALID_KINDS: frozenset[str] = frozenset(
    {
        "message",
        "handoff",
        "status",
        "blocker",
        "result",
        "directive",
        "heartbeat",
        "alert",
        "receipt",
    }
)
_VALID_PRIORITIES: frozenset[str] = frozenset({"low", "normal", "high", "urgent", "critical"})
_VALID_LEVELS: frozenset[str] = frozenset({"L0", "L1", "L2", "L3"})


_ENGINE_NAME = "bus_envelope_lint_s0"
_BACKEND_NATIVE = "native_blood_s0"
_BACKEND_NATIVE_FAILED = "native_blood_s0_failed"
_BACKEND_PYTHON = "python_fallback"


def _elapsed_ms(t0_ns: int) -> float:
    return round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 3)


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _has_whitespace(value: str) -> bool:
    return any(ch in (" ", "\t", "\n", "\r") for ch in value)


def _is_valid_iso_timestamp(ts: str) -> bool:
    if len(ts) < 10:
        return False
    return ("-" in ts) and (":" in ts) and ("T" in ts or " " in ts)


def _str_field(data: dict[str, Any], key: str) -> str:
    val = data.get(key)
    return val if isinstance(val, str) else ""


def resolve_bus_envelope_lint_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``bus_envelope_lint_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("bus_envelope_lint_s0.exe", "bus_envelope_lint_s0")
        if sys.platform == "win32"
        else ("bus_envelope_lint_s0", "bus_envelope_lint_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "bus_envelope_lint_s0" / "target" / "release",
        Path("fractalpus-native") / "bus_envelope_lint_s0" / "build",
        Path("fractalpus-native") / "bus_envelope_lint_s0" / "target",
        Path("fractalpus-native") / "bus_envelope_lint_s0",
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


def _invoke_native(binary: Path, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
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
    except (OSError, subprocess.SubprocessError):
        return None, "native_exec_error"
    if proc.returncode != 0:
        return None, "native_nonzero_exit"
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None, "native_empty_stdout"
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return None, "native_invalid_json"
    if not isinstance(parsed, dict):
        return None, "native_non_object_json"
    if parsed.get("ok") is not True:
        return None, "native_failed"
    return parsed, None


def _lint_envelope_python(envelope: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    env_id = _str_field(envelope, "id")
    sender = _str_field(envelope, "sender")
    recipient = _str_field(envelope, "recipient")
    kind = _str_field(envelope, "kind")
    priority = _str_field(envelope, "priority")
    timestamp = _str_field(envelope, "timestamp")

    if not env_id.strip():
        errors.append("missing_field:id")
    if not sender.strip():
        errors.append("missing_field:sender")
    elif _has_whitespace(sender):
        errors.append("malformed_id:sender")
    if not recipient.strip():
        errors.append("missing_field:recipient")
    elif _has_whitespace(recipient):
        errors.append("malformed_id:recipient")
    if not kind.strip():
        errors.append("missing_field:kind")
    elif kind not in _VALID_KINDS:
        errors.append(f"invalid_kind:{kind}")
    if priority and priority not in _VALID_PRIORITIES:
        errors.append(f"invalid_priority:{priority}")
    if not timestamp.strip():
        errors.append("missing_field:timestamp")
    elif not _is_valid_iso_timestamp(timestamp):
        errors.append(f"invalid_timestamp:{timestamp}")

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "backend": "python_fallback",
    }


def _lint_card_python(card: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    slot = _str_field(card, "slot")
    cid = _str_field(card, "cid")
    level = _str_field(card, "level")
    role = _str_field(card, "role")
    updated_utc = _str_field(card, "updated_utc")

    if not slot.strip():
        errors.append("missing_field:slot")
    if not cid.strip():
        errors.append("missing_field:cid")
    elif _has_whitespace(cid):
        errors.append("malformed_id:cid")
    if not level.strip():
        errors.append("missing_field:level")
    elif level not in _VALID_LEVELS:
        errors.append(f"invalid_level:{level}")
    if not role.strip():
        errors.append("missing_field:role")
    if not updated_utc.strip():
        errors.append("missing_field:updated_utc")
    elif not _is_valid_iso_timestamp(updated_utc):
        errors.append(f"invalid_timestamp:{updated_utc}")

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "backend": "python_fallback",
    }


def _native_failure_result(
    reason: str,
    t0_ns: int,
    *,
    include_valid: bool,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "error_code": "NATIVE_FAILURE",
        "engine": _ENGINE_NAME,
        "backend": _BACKEND_NATIVE_FAILED,
        "used_native": False,
        "fallback_reason": reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": False,
        "parity_mismatch": None,
    }
    if include_valid:
        out["valid"] = False
    return out


def _parity_mismatch_result(
    mismatch: dict[str, Any],
    t0_ns: int,
) -> dict[str, Any]:
    return {
        "ok": False,
        "valid": False,
        "error_code": "PARITY_MISMATCH",
        "engine": _ENGINE_NAME,
        "backend": _BACKEND_NATIVE,
        "used_native": True,
        "fallback_reason": "parity_mismatch",
        "elapsed_ms": _elapsed_ms(t0_ns),
        "parity_ok": False,
        "parity_mismatch": mismatch,
    }


def _enrich_native_result(
    res: dict[str, Any],
    t0_ns: int,
    *,
    parity_ok: bool | None,
) -> dict[str, Any]:
    out = dict(res)
    out["engine"] = _ENGINE_NAME
    out["backend"] = _BACKEND_NATIVE
    out["used_native"] = True
    out["fallback_reason"] = None
    out["elapsed_ms"] = _elapsed_ms(t0_ns)
    out["parity_ok"] = parity_ok
    out["parity_mismatch"] = None
    return out


def _enrich_python_result(
    res: dict[str, Any],
    t0_ns: int,
    *,
    fallback_reason: str | None,
) -> dict[str, Any]:
    out = dict(res)
    out["engine"] = _ENGINE_NAME
    out["backend"] = _BACKEND_PYTHON
    out["used_native"] = False
    out["fallback_reason"] = fallback_reason
    out["elapsed_ms"] = _elapsed_ms(t0_ns)
    out["parity_ok"] = None
    out["parity_mismatch"] = None
    return out


def lint_envelope(
    envelope: dict[str, Any],
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Validate a bus message envelope using native S0 when available."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None
    if not prefer_native:
        fallback_reason = "prefer_native_false"
    elif _env_disabled():
        fallback_reason = "native_disabled"
    else:
        binary = resolve_bus_envelope_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "binary_not_found"
        else:
            res, err = _invoke_native(binary, {"op": "lint_envelope", "envelope": envelope})
            if res is None:
                reason = err or "native_failed"
                if fail_closed:
                    return _native_failure_result(reason, t0_ns, include_valid=True)
                fallback_reason = reason
            else:
                parity_ok: bool | None = None
                if verify_parity:
                    py_res = _lint_envelope_python(envelope)
                    native_valid = res.get("valid")
                    native_errors = res.get("errors")
                    py_valid = py_res["valid"]
                    py_errors = py_res["errors"]
                    if native_valid != py_valid or native_errors != py_errors:
                        return _parity_mismatch_result(
                            {
                                "native_valid": native_valid,
                                "python_valid": py_valid,
                                "native_errors": native_errors,
                                "python_errors": py_errors,
                            },
                            t0_ns,
                        )
                    parity_ok = True
                return _enrich_native_result(res, t0_ns, parity_ok=parity_ok)
    return _enrich_python_result(_lint_envelope_python(envelope), t0_ns, fallback_reason=fallback_reason)


def lint_directory_card(
    card: dict[str, Any],
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Validate a bus directory card using native S0 when available."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None
    if not prefer_native:
        fallback_reason = "prefer_native_false"
    elif _env_disabled():
        fallback_reason = "native_disabled"
    else:
        binary = resolve_bus_envelope_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "binary_not_found"
        else:
            res, err = _invoke_native(binary, {"op": "lint_card", "card": card})
            if res is None:
                reason = err or "native_failed"
                if fail_closed:
                    return _native_failure_result(reason, t0_ns, include_valid=True)
                fallback_reason = reason
            else:
                parity_ok: bool | None = None
                if verify_parity:
                    py_res = _lint_card_python(card)
                    native_valid = res.get("valid")
                    native_errors = res.get("errors")
                    py_valid = py_res["valid"]
                    py_errors = py_res["errors"]
                    if native_valid != py_valid or native_errors != py_errors:
                        return _parity_mismatch_result(
                            {
                                "native_valid": native_valid,
                                "python_valid": py_valid,
                                "native_errors": native_errors,
                                "python_errors": py_errors,
                            },
                            t0_ns,
                        )
                    parity_ok = True
                return _enrich_native_result(res, t0_ns, parity_ok=parity_ok)
    return _enrich_python_result(_lint_card_python(card), t0_ns, fallback_reason=fallback_reason)


def self_test(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Return engine metadata from native S0 or honest Python fallback."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None
    if not prefer_native:
        fallback_reason = "prefer_native_false"
    elif _env_disabled():
        fallback_reason = "native_disabled"
    else:
        binary = resolve_bus_envelope_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "binary_not_found"
        else:
            res, err = _invoke_native(binary, {"op": "self_test"})
            if res is None:
                reason = err or "native_failed"
                if fail_closed:
                    return _native_failure_result(reason, t0_ns, include_valid=False)
                fallback_reason = reason
            else:
                parity_ok: bool | None = True if verify_parity else None
                return _enrich_native_result(res, t0_ns, parity_ok=parity_ok)
    return _enrich_python_result(
        {
            "ok": True,
            "backend": _BACKEND_PYTHON,
            "engine": _ENGINE_NAME,
            "version": "0.1.0",
        },
        t0_ns,
        fallback_reason=fallback_reason,
    )
