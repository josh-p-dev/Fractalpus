"""Pure-Blood S0 RSI scar deduplication, non-resurrection, and pendulum bridge.

Discovers the compiled ``scar_dedup_s0`` native binary when available and falls
back honestly to a deterministic pure-Python reference implementation that
matches Blood S0 byte-for-byte when absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_SCAR_DEDUP_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_SCAR_DEDUP_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 30.0
_SCAR_SIGNATURE_REQUIRED_FIELDS: tuple[str, ...] = (
    "total",
    "unique_count",
    "duplicate_count",
    "empty_count",
    "entries",
    "groups",
)
_SHA256_CACHE: dict[tuple[str, int, int], str] = {}


class ScarDedupParityError(RuntimeError):
    """Raised on fail-closed scar signature parity mismatch or native errors."""


def _file_sha256(path: Path | None) -> str | None:
    """Compute hex SHA-256 of ``path``, cached by ``(str(path), st_mtime_ns, st_size)``."""
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _SHA256_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    _SHA256_CACHE[cache_key] = digest
    return digest

_FNV_MASK64 = 0xFFFFFFFFFFFFFFFF
_FNV_PRIME = 0x00000100000001B3
_FNV_H1_INIT = 0xCBF29CE484222325
_FNV_H2_INIT = 0x84222325CBF29CE4
_ASCII_WS = " \t\r\n"


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _strip_bom(text: str) -> str:
    return text.lstrip("\ufeff")


def _trim_ascii_ws(text: str) -> str:
    return text.strip(_ASCII_WS)


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in text)


def _collapse_ascii_ws(text: str) -> str:
    out: list[str] = []
    in_ws = False
    for ch in text:
        if ch in _ASCII_WS:
            if not in_ws:
                out.append(" ")
                in_ws = True
        else:
            out.append(ch)
            in_ws = False
    return "".join(out)


def _normalize_field(
    value: Any,
    *,
    is_file: bool = False,
    collapse_ws: bool = False,
) -> str:
    raw = "" if value is None else str(value)
    norm = _ascii_lower(_trim_ascii_ws(_strip_bom(raw)))
    if is_file:
        norm = norm.replace("\\", "/")
    if collapse_ws:
        norm = _collapse_ascii_ws(norm)
    return norm


def _normalize_scar_dict(scar: Mapping[str, Any]) -> dict[str, str]:
    """Normalize the four canonical scar fields matching Blood S0 byte-for-byte."""
    return {
        "file": _normalize_field(scar.get("file"), is_file=True),
        "symbol": _normalize_field(scar.get("symbol")),
        "error_signature": _normalize_field(scar.get("error_signature"), collapse_ws=True),
        "mast_category": _normalize_field(scar.get("mast_category")),
    }


def _canonical_scar_string(norm_scar: Mapping[str, str]) -> str:
    file_s = norm_scar["file"]
    symbol_s = norm_scar["symbol"]
    error_sig_s = norm_scar["error_signature"]
    mast_cat_s = norm_scar["mast_category"]

    file_b = len(file_s.encode("utf-8"))
    symbol_b = len(symbol_s.encode("utf-8"))
    error_sig_b = len(error_sig_s.encode("utf-8"))
    mast_cat_b = len(mast_cat_s.encode("utf-8"))

    return (
        f"{file_b}:{file_s}|"
        f"{symbol_b}:{symbol_s}|"
        f"{error_sig_b}:{error_sig_s}|"
        f"{mast_cat_b}:{mast_cat_s}"
    )


def _fnv1a_128_hex(data: bytes) -> str:
    h1 = _FNV_H1_INIT
    h2 = _FNV_H2_INIT
    for b in data:
        h1 = ((h1 ^ b) * _FNV_PRIME) & _FNV_MASK64
        h2 = ((h2 ^ (b ^ 0x5A)) * _FNV_PRIME) & _FNV_MASK64
    return f"{h1:016x}{h2:016x}"


def _fingerprint_scar_python(scar: Mapping[str, Any]) -> tuple[str, str]:
    norm = _normalize_scar_dict(scar)
    canonical = _canonical_scar_string(norm)
    fp = _fnv1a_128_hex(canonical.encode("utf-8"))
    return fp, canonical


def _normalize_fp_string(value: str) -> str:
    return _ascii_lower(_trim_ascii_ws(_strip_bom(value)))


def _coerce_fingerprint_list(items: Iterable[Any] | None) -> list[str]:
    if items is None:
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            fp, _ = _fingerprint_scar_python(item)
            out.append(fp)
        else:
            out.append(_normalize_fp_string(str(item)))
    return out


def _detect_pendulum_sequence(seq: Sequence[str]) -> tuple[bool, int]:
    n = len(seq)
    if n < 3:
        return (False, 0)
    last = seq[-1]
    for length in range(2, n):
        if last == seq[n - 1 - length] and any(
            seq[k] != last for k in range(n - length, n - 1)
        ):
            return (True, length)
    return (False, 0)


def _select_reason(
    *,
    pendulum_detected: bool,
    is_resurrection: bool,
    is_duplicate: bool,
) -> str:
    if pendulum_detected:
        return "pendulum_cycle_detected"
    if is_resurrection:
        return "resurrection_of_resolved_scar"
    if is_duplicate:
        return "duplicate_scar"
    return "novel"


def resolve_scar_dedup_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``scar_dedup_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("scar_dedup_s0.exe", "scar_dedup_s0")
        if sys.platform == "win32"
        else ("scar_dedup_s0", "scar_dedup_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "scar_dedup_s0" / "target" / "release",
        Path("fractalpus-native") / "scar_dedup_s0" / "build",
        Path("fractalpus-native") / "scar_dedup_s0" / "target",
        Path("fractalpus-native") / "scar_dedup_s0",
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

    if proc.returncode != 0:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    if parsed.get("ok") is False:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        return None, f"native_failed:{err_code}"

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
    binary = resolve_scar_dedup_s0_binary(binary_path=binary_path)
    if binary is None:
        return None, "native_binary_not_found"
    return _invoke_native(binary, payload)


def _elapsed_ms(t0_ns: int) -> float:
    return round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)


def fingerprint_scar(
    scar: Mapping[str, Any],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Compute canonical string and 128-bit dual-lane FNV-1a hex fingerprint."""
    t0_ns = time.perf_counter_ns()
    norm_scar = _normalize_scar_dict(scar)
    native_res, fallback_reason = _try_native_or_reason(
        {"op": "fingerprint", "scar": norm_scar},
        binary_path=binary_path,
        force_python=force_python,
    )
    if (
        native_res is not None
        and "fingerprint" in native_res
        and "canonical" in native_res
    ):
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "fingerprint": str(native_res["fingerprint"]),
            "canonical": str(native_res["canonical"]),
        }

    if native_res is not None:
        fallback_reason = "native_missing_required_fields"

    canonical = _canonical_scar_string(norm_scar)
    fp = _fnv1a_128_hex(canonical.encode("utf-8"))
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "fingerprint": fp,
        "canonical": canonical,
    }


def detect_pendulum(
    history: Iterable[Any],
    *,
    candidate: Any | None = None,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Detect whether the tail of ``history`` (plus optional ``candidate``) closes a cycle."""
    t0_ns = time.perf_counter_ns()
    seq = _coerce_fingerprint_list(history)
    if candidate is not None:
        if isinstance(candidate, Mapping):
            fp, _ = _fingerprint_scar_python(candidate)
            seq.append(fp)
        else:
            seq.append(_normalize_fp_string(str(candidate)))

    native_res, fallback_reason = _try_native_or_reason(
        {"op": "detect_pendulum", "history": seq},
        binary_path=binary_path,
        force_python=force_python,
    )
    if (
        native_res is not None
        and "pendulum_detected" in native_res
        and "cycle_length" in native_res
    ):
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "pendulum_detected": bool(native_res["pendulum_detected"]),
            "cycle_length": int(native_res["cycle_length"]),
        }

    if native_res is not None:
        fallback_reason = "native_missing_required_fields"

    detected, cycle_len = _detect_pendulum_sequence(seq)
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "pendulum_detected": detected,
        "cycle_length": cycle_len,
    }


def _evaluate_batch_python(
    norm_scars: Sequence[Mapping[str, str]],
    *,
    resolved_fps: Sequence[str],
    seen_fps: Sequence[str],
    history_fps: Sequence[str],
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    resolved_set = set(resolved_fps)
    seen_set = set(seen_fps)
    seq = list(history_fps)

    results: list[dict[str, Any]] = []
    novel_count = 0
    duplicate_count = 0
    resurrection_count = 0
    pendulum_count = 0
    any_pendulum = False
    last_cycle_length = 0

    for norm_scar in norm_scars:
        canonical = _canonical_scar_string(norm_scar)
        fp = _fnv1a_128_hex(canonical.encode("utf-8"))
        is_resurrection = fp in resolved_set
        is_duplicate = fp in seen_set
        seen_set.add(fp)
        seq.append(fp)

        pendulum_detected, cycle_length = _detect_pendulum_sequence(seq)
        reason = _select_reason(
            pendulum_detected=pendulum_detected,
            is_resurrection=is_resurrection,
            is_duplicate=is_duplicate,
        )

        if reason == "novel":
            novel_count += 1
        if is_duplicate:
            duplicate_count += 1
        if is_resurrection:
            resurrection_count += 1
        if pendulum_detected:
            pendulum_count += 1
            any_pendulum = True
            last_cycle_length = cycle_length

        results.append(
            {
                "is_duplicate": is_duplicate,
                "is_resurrection": is_resurrection,
                "pendulum_detected": pendulum_detected,
                "cycle_length": cycle_length,
                "fingerprint": fp,
                "reason": reason,
            }
        )

    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "total": len(results),
        "novel_count": novel_count,
        "duplicate_count": duplicate_count,
        "resurrection_count": resurrection_count,
        "pendulum_count": pendulum_count,
        "pendulum_detected": any_pendulum,
        "cycle_length": last_cycle_length,
        "results": results,
    }


def _format_native_batch_result(
    native_res: Mapping[str, Any],
    *,
    t0_ns: int,
) -> dict[str, Any] | None:
    raw_results = native_res.get("results")
    if not isinstance(raw_results, list):
        return None
    formatted_results: list[dict[str, Any]] = []
    for item in raw_results:
        if not isinstance(item, Mapping):
            return None
        formatted_results.append(
            {
                "is_duplicate": bool(item.get("is_duplicate", False)),
                "is_resurrection": bool(item.get("is_resurrection", False)),
                "pendulum_detected": bool(item.get("pendulum_detected", False)),
                "cycle_length": int(item.get("cycle_length", 0)),
                "fingerprint": str(item.get("fingerprint", "")),
                "reason": str(item.get("reason", "novel")),
            }
        )

    novel_count = int(
        native_res.get(
            "novel_count",
            sum(1 for r in formatted_results if r["reason"] == "novel"),
        )
    )
    duplicate_count = int(
        native_res.get(
            "duplicate_count",
            sum(1 for r in formatted_results if r["is_duplicate"]),
        )
    )
    resurrection_count = int(
        native_res.get(
            "resurrection_count",
            sum(1 for r in formatted_results if r["is_resurrection"]),
        )
    )
    pendulum_count = int(
        native_res.get(
            "pendulum_count",
            sum(1 for r in formatted_results if r["pendulum_detected"]),
        )
    )
    pendulum_detected = bool(native_res.get("pendulum_detected", pendulum_count > 0))
    if "cycle_length" in native_res:
        cycle_length = int(native_res["cycle_length"])
    else:
        cycle_length = 0
        for r in formatted_results:
            if r["pendulum_detected"]:
                cycle_length = r["cycle_length"]

    return {
        "ok": True,
        "backend": "native_blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "total": int(native_res.get("total", len(formatted_results))),
        "novel_count": novel_count,
        "duplicate_count": duplicate_count,
        "resurrection_count": resurrection_count,
        "pendulum_count": pendulum_count,
        "pendulum_detected": pendulum_detected,
        "cycle_length": cycle_length,
        "results": formatted_results,
    }


def dedup_scars(
    scars: Iterable[Mapping[str, Any]],
    *,
    resolved_scars: Iterable[Any] | None = None,
    seen_fingerprints: Iterable[Any] | None = None,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Deduplicate scars and detect resurrections against resolved scars."""
    t0_ns = time.perf_counter_ns()
    norm_scars = [_normalize_scar_dict(s) for s in scars]
    resolved_fps = _coerce_fingerprint_list(resolved_scars)
    seen_fps = _coerce_fingerprint_list(seen_fingerprints)

    native_res, fallback_reason = _try_native_or_reason(
        {
            "op": "dedup",
            "scars": norm_scars,
            "resolved_fingerprints": resolved_fps,
            "seen_fingerprints": seen_fps,
        },
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None:
        formatted = _format_native_batch_result(native_res, t0_ns=t0_ns)
        if formatted is not None:
            return formatted
        fallback_reason = "native_missing_required_fields"

    return _evaluate_batch_python(
        norm_scars,
        resolved_fps=resolved_fps,
        seen_fps=seen_fps,
        history_fps=(),
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def evaluate_scar_batch(
    scars: Iterable[Mapping[str, Any]],
    *,
    resolved_scars: Iterable[Any] | None = None,
    seen_fingerprints: Iterable[Any] | None = None,
    history: Iterable[Any] | None = None,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Evaluate a scar batch with dedup, non-resurrection, and pendulum detection."""
    t0_ns = time.perf_counter_ns()
    norm_scars = [_normalize_scar_dict(s) for s in scars]
    resolved_fps = _coerce_fingerprint_list(resolved_scars)
    seen_fps = _coerce_fingerprint_list(seen_fingerprints)
    history_fps = _coerce_fingerprint_list(history)

    native_res, fallback_reason = _try_native_or_reason(
        {
            "op": "evaluate_batch",
            "scars": norm_scars,
            "resolved_fingerprints": resolved_fps,
            "seen_fingerprints": seen_fps,
            "history": history_fps,
        },
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None:
        formatted = _format_native_batch_result(native_res, t0_ns=t0_ns)
        if formatted is not None:
            return formatted
        fallback_reason = "native_missing_required_fields"

    return _evaluate_batch_python(
        norm_scars,
        resolved_fps=resolved_fps,
        seen_fps=seen_fps,
        history_fps=history_fps,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def dedup_scar_signatures_python(
    scars: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Pure-Python reference for YK-2 ``scar_dedup_s0`` ``scar_signature``."""
    sig_to_group: dict[str, int] = {}
    entries: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    unique_count = 0
    duplicate_count = 0
    empty_count = 0

    for idx, scar in enumerate(scars):
        norm = _normalize_scar_dict(scar)
        canonical = _canonical_scar_string(norm)
        if canonical == "0:|0:|0:|0:":
            empty_count += 1
            entries.append(
                {
                    "index": idx,
                    "signature": "",
                    "canonical": canonical,
                    "is_empty": True,
                    "is_duplicate": False,
                    "first_index": idx,
                    "reason": "empty_scar",
                }
            )
            continue

        sig = _fnv1a_128_hex(canonical.encode("utf-8"))
        if sig in sig_to_group:
            group = groups[sig_to_group[sig]]
            indices: list[int] = group["indices"]
            first_idx = indices[0]
            group["count"] = int(group["count"]) + 1
            indices.append(idx)
            duplicate_count += 1
            entries.append(
                {
                    "index": idx,
                    "signature": sig,
                    "canonical": canonical,
                    "is_empty": False,
                    "is_duplicate": True,
                    "first_index": first_idx,
                    "reason": "duplicate_signature",
                }
            )
        else:
            sig_to_group[sig] = len(groups)
            groups.append(
                {
                    "signature": sig,
                    "canonical": canonical,
                    "count": 1,
                    "indices": [idx],
                }
            )
            unique_count += 1
            entries.append(
                {
                    "index": idx,
                    "signature": sig,
                    "canonical": canonical,
                    "is_empty": False,
                    "is_duplicate": False,
                    "first_index": idx,
                    "reason": "unique_signature",
                }
            )

    return {
        "ok": True,
        "backend": "python_fallback",
        "schema_version": "1.0",
        "total": len(entries),
        "unique_count": unique_count,
        "duplicate_count": duplicate_count,
        "empty_count": empty_count,
        "entries": entries,
        "groups": groups,
        "error_code": "",
        "error": "",
    }


def verify_scar_signature_parity(
    native_payload: Mapping[str, Any],
    reference_payload: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    """Compare native and Python reference ``scar_signature`` payloads."""
    mismatches = [
        field
        for field in _SCAR_SIGNATURE_REQUIRED_FIELDS
        if native_payload.get(field) != reference_payload.get(field)
    ]
    return (len(mismatches) == 0, mismatches)


def dedup_scar_signatures(
    scars: Iterable[Mapping[str, Any]],
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    force_python: bool = False,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Deduplicate scar signatures via YK-2 ``scar_dedup_s0`` with optional parity check."""
    t0_ns = time.perf_counter_ns()
    norm_scars = [_normalize_scar_dict(s) for s in scars]

    fallback_reason: str | None = None
    binary: Path | None = None
    binary_sha256: str | None = None
    native_res: dict[str, Any] | None = None

    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_scar_dedup_s0_binary(
            binary_path=binary_path,
            repo_root=repo_root,
        )
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            binary_sha256 = _file_sha256(binary)
            native_res, fallback_reason = _invoke_native(
                binary,
                {"op": "scar_signature", "scars": norm_scars},
            )
            if native_res is not None:
                missing = [
                    field
                    for field in _SCAR_SIGNATURE_REQUIRED_FIELDS
                    if field not in native_res
                ]
                if missing:
                    fallback_reason = (
                        f"native_missing_required_fields:{','.join(missing)}"
                    )
                    native_res = None

    if native_res is not None:
        parity_checked = False
        parity_ok: bool | None = None
        parity_mismatch_fields: list[str] = []
        mismatch_reason: str | None = None
        ok = True

        if verify_parity or fail_closed:
            parity_checked = True
            reference = dedup_scar_signatures_python(norm_scars)
            parity_ok, parity_mismatch_fields = verify_scar_signature_parity(
                native_res,
                reference,
            )
            if not parity_ok:
                mismatch_reason = (
                    "scar_signature_parity_mismatch:"
                    + ",".join(parity_mismatch_fields)
                )
                if fail_closed:
                    raise ScarDedupParityError(mismatch_reason)
                ok = False

        return {
            "ok": ok,
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "parity_checked": parity_checked,
            "parity_ok": parity_ok,
            "parity_mismatch_fields": parity_mismatch_fields,
            "mismatch_reason": mismatch_reason,
            "binary_sha256": binary_sha256,
            "schema_version": str(native_res.get("schema_version", "1.0")),
            "total": int(native_res["total"]),
            "unique_count": int(native_res["unique_count"]),
            "duplicate_count": int(native_res["duplicate_count"]),
            "empty_count": int(native_res["empty_count"]),
            "entries": native_res["entries"],
            "groups": native_res["groups"],
            "error_code": str(native_res.get("error_code", "")),
            "error": str(native_res.get("error", "")),
        }

    if fail_closed and not force_python:
        raise ScarDedupParityError(
            f"scar_signature_native_unavailable:{fallback_reason}"
        )

    reference = dedup_scar_signatures_python(norm_scars)
    reference.update(
        {
            "used_native": False,
            "fallback_reason": fallback_reason,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "parity_checked": False,
            "parity_ok": None,
            "parity_mismatch_fields": [],
            "mismatch_reason": None,
            "binary_sha256": binary_sha256,
        }
    )
    return reference


__all__ = [
    "ScarDedupParityError",
    "dedup_scar_signatures",
    "dedup_scar_signatures_python",
    "dedup_scars",
    "detect_pendulum",
    "evaluate_scar_batch",
    "fingerprint_scar",
    "resolve_scar_dedup_s0_binary",
    "verify_scar_signature_parity",
]
