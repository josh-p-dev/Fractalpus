# cli-only-intentional: reason=pure-blood-s0-scar-cluster-bridge-awaiting-rsi-daemon-wiring expiry=2027-03-31
"""Pure-Blood S0 error-signature scar clusterer & prose noise filter bridge.

Discovers the compiled ``scar_cluster_s0`` native binary when available and
falls back honestly to a deterministic pure-Python parity implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_SCAR_CLUSTER_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_SCAR_CLUSTER_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 30.0

_FNV_MASK64 = 0xFFFFFFFFFFFFFFFF
_FNV_PRIME = 0x00000100000001B3
_FNV_H1_INIT = 0xCBF29CE484222325

_ERROR_TOKENS = (
    "error",
    "exception",
    "failed",
    "traceback",
    "panic",
    "timeout",
    "exit=",
    "errno",
    "permission",
    "not found",
    "assert",
)

_RE_ISO_TS = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b",
    re.IGNORECASE,
)
_RE_HEX = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_RE_WIN_PATH = re.compile(r"\b[a-z]:[\\/][^\s:'\"]+", re.IGNORECASE)
_RE_TMP_PATH = re.compile(r"(?:/tmp/|/var/tmp/)[^\s:'\"]+", re.IGNORECASE)
_RE_LINE_NUM = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_RE_COLON_NUM = re.compile(r":\d+\b")
_RE_DIGITS = re.compile(r"\d+")
_RE_WS = re.compile(r"\s+")


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _fnv1a_64_hex(text: str) -> str:
    h = _FNV_H1_INIT
    for b in text.encode("utf-8"):
        h = ((h ^ b) * _FNV_PRIME) & _FNV_MASK64
    return f"sc-{h:016x}"


def _elapsed_ms(t0_ns: int) -> float:
    return round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)


def is_prose_noise(text: str) -> bool:
    """Return True if ``text`` is blank, markdown chrome, or non-error prose."""
    trimmed = (text or "").lstrip("\ufeff").strip()
    if not trimmed:
        return True
    if trimmed.startswith(("#", ">", "---")):
        return True
    lower = trimmed.lower()
    return not any(tok in lower for tok in _ERROR_TOKENS)


def normalize_error_signature(raw: str) -> str:
    """Normalize an error string by stripping volatile timestamps, paths, hex, and numbers."""
    text = (raw or "").lstrip("\ufeff").strip().lower()
    if not text:
        return ""
    text = _RE_ISO_TS.sub("<ts>", text)
    text = _RE_WIN_PATH.sub("<path>", text)
    text = _RE_TMP_PATH.sub("<path>", text)
    text = _RE_HEX.sub("<hex>", text)
    text = _RE_LINE_NUM.sub("line <n>", text)
    text = _RE_COLON_NUM.sub(":<n>", text)
    text = _RE_DIGITS.sub("<n>", text)
    text = text.replace("\\", "/")
    text = _RE_WS.sub(" ", text).strip()
    return text


def resolve_scar_cluster_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``scar_cluster_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("scar_cluster_s0.exe", "scar_cluster_s0")
        if sys.platform == "win32"
        else ("scar_cluster_s0", "scar_cluster_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "scar_cluster_s0" / "target" / "release",
        Path("fractalpus-native") / "scar_cluster_s0" / "build",
        Path("fractalpus-native") / "scar_cluster_s0" / "target",
        Path("fractalpus-native") / "scar_cluster_s0",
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
    binary = resolve_scar_cluster_s0_binary(binary_path=binary_path)
    if binary is None:
        return None, "native_binary_not_found"
    return _invoke_native(binary, payload)


def _coerce_items(items: Iterable[Mapping[str, Any] | str]) -> list[dict[str, str]]:
    coerced: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, Mapping):
            coerced.append(
                {
                    "id": "" if item.get("id") is None else str(item.get("id")),
                    "text": "" if item.get("text") is None else str(item.get("text")),
                    "file": "" if item.get("file") is None else str(item.get("file")),
                    "error_signature": (
                        ""
                        if item.get("error_signature") is None
                        else str(item.get("error_signature"))
                    ),
                }
            )
        else:
            coerced.append(
                {
                    "id": "",
                    "text": "" if item is None else str(item),
                    "file": "",
                    "error_signature": "",
                }
            )
    return coerced


def cluster_scars(
    scars: Iterable[Mapping[str, Any] | str],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Filter prose noise, normalize error signatures, and cluster deterministically."""
    t0_ns = time.perf_counter_ns()
    coerced = _coerce_items(scars)

    native_res, fallback_reason = _try_native_or_reason(
        {"op": "cluster", "scars": coerced},
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None and isinstance(native_res.get("clusters"), list):
        clusters = native_res["clusters"]
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "total_input": int(native_res.get("total_input", len(coerced))),
            "noise_filtered": int(native_res.get("noise_filtered", 0)),
            "cluster_count": int(native_res.get("cluster_count", len(clusters))),
            "clusters": clusters,
        }

    if native_res is not None:
        fallback_reason = "native_missing_required_fields"

    noise_filtered = 0
    groups: dict[str, dict[str, Any]] = {}
    for item in coerced:
        source = item["error_signature"].strip() or item["text"]
        if is_prose_noise(source):
            noise_filtered += 1
            continue
        sig = normalize_error_signature(source)
        if not sig:
            noise_filtered += 1
            continue
        entry = groups.get(sig)
        if entry is None:
            entry = {
                "cluster_id": _fnv1a_64_hex(sig),
                "signature": sig,
                "count": 0,
                "representative": source.strip(),
                "ids": [],
            }
            groups[sig] = entry
        entry["count"] += 1
        item_id = item["id"].strip()
        if item_id:
            entry["ids"].append(item_id)

    clusters_out = sorted(
        groups.values(),
        key=lambda c: (-c["count"], c["signature"]),
    )
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "total_input": len(coerced),
        "noise_filtered": noise_filtered,
        "cluster_count": len(clusters_out),
        "clusters": clusters_out,
    }


def self_test(
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Check native ``scar_cluster_s0`` availability or return honest fallback status."""
    t0_ns = time.perf_counter_ns()
    native_res, fallback_reason = _try_native_or_reason(
        {"op": "self_test"},
        binary_path=binary_path,
        force_python=force_python,
    )
    if native_res is not None:
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "used_native": True,
            "fallback_reason": None,
            "elapsed_ms": _elapsed_ms(t0_ns),
            "engine": str(native_res.get("engine", "scar_cluster_s0")),
            "version": str(native_res.get("version", "0.1.0")),
        }
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": _elapsed_ms(t0_ns),
        "engine": "scar_cluster_s0",
        "version": "0.1.0",
    }


__all__ = [
    "cluster_scars",
    "is_prose_noise",
    "normalize_error_signature",
    "resolve_scar_cluster_s0_binary",
    "self_test",
]
