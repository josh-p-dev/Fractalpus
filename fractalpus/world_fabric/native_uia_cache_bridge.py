"""Pure-stdlib bridge for the ``uia_cache_s0`` read-only UIA perception cache validator.

Canon Law 1: Strictly read-only perception cache key/staleness validation.
Zero mutation, action, click, or input synthesis code.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_TTL_MS = 5000
_BIN_NAME = "uia_cache_s0.exe" if os.name == "nt" else "uia_cache_s0"


def find_uia_cache_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate the compiled ``uia_cache_s0`` binary if installed or built locally."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    env_path = os.environ.get("FRACTALPUS_UIA_CACHE_S0_BIN")
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return candidate

    which_hit = shutil.which("uia_cache_s0")
    if which_hit:
        return Path(which_hit)

    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "fractalpus-native" / "uia_cache_s0" / "build" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "uia_cache_s0" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "uia_cache_s0" / "target" / "debug" / _BIN_NAME,
        repo_root / "fractalpus-native" / "build" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "target" / "debug" / _BIN_NAME,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    raw_cache_epoch = payload.get("cache_epoch")
    raw_frame_epoch = payload.get("frame_epoch")
    return {
        "window_id": str(payload.get("window_id", "")),
        "tree_hash": str(payload.get("tree_hash", "")),
        "cached_tree_hash": str(payload.get("cached_tree_hash", "")),
        "age_ms": int(payload.get("age_ms", 0)),
        "ttl_ms": int(payload.get("ttl_ms", DEFAULT_TTL_MS)),
        "focus_changed": bool(payload.get("focus_changed", False)),
        "geometry_changed": bool(payload.get("geometry_changed", False)),
        "cache_epoch": int(raw_cache_epoch) if raw_cache_epoch is not None else None,
        "frame_epoch": int(raw_frame_epoch) if raw_frame_epoch is not None else None,
    }


def _fail_safe_miss(
    reason_code: str,
    *,
    backend: str = "stdlib_fallback",
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "backend": backend,
        "read_only": True,
        "fallback_reason": fallback_reason,
        "cache_key": "",
        "verdict": "miss",
        "reason_codes": [reason_code],
        "is_fresh": False,
        "age_ms": -1,
    }


def evaluate_uia_cache_stdlib(raw_input: dict[str, Any] | str | bytes) -> dict[str, Any]:
    """Deterministic pure-stdlib read-only UIA perception cache validator."""
    if isinstance(raw_input, (str, bytes)):
        text = raw_input.decode("utf-8", errors="replace") if isinstance(raw_input, bytes) else raw_input
        if not text.strip():
            return _fail_safe_miss("EMPTY_INPUT")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return _fail_safe_miss("MALFORMED_INPUT")
        if not isinstance(decoded, dict):
            return _fail_safe_miss("MALFORMED_INPUT")
        payload = decoded
    elif isinstance(raw_input, dict):
        payload = raw_input
    else:
        return _fail_safe_miss("MALFORMED_INPUT")

    try:
        inp = _normalize_payload(payload)
    except (TypeError, ValueError):
        return _fail_safe_miss("MALFORMED_INPUT")

    win_id = inp["window_id"].strip()
    tree_h = inp["tree_hash"].strip()
    cached_h = inp["cached_tree_hash"].strip()
    cache_key = f"{win_id}|{tree_h}"
    threshold = inp["ttl_ms"] if inp["ttl_ms"] > 0 else DEFAULT_TTL_MS
    reasons: list[str] = []
    verdict = "hit"

    if not win_id or not tree_h:
        verdict = "miss"
        reasons.append("INVALID_KEY")
    elif not cached_h:
        verdict = "miss"
        reasons.append("CACHE_MISS")
    else:
        if cached_h != tree_h:
            verdict = "stale"
            reasons.append("TREE_HASH_MISMATCH")
        if inp["focus_changed"]:
            verdict = "stale"
            reasons.append("FOCUS_CHANGED")
        if inp["geometry_changed"]:
            verdict = "stale"
            reasons.append("GEOMETRY_CHANGED")
        if inp["age_ms"] < 0:
            verdict = "stale"
            reasons.append("NEGATIVE_AGE")
        elif inp["age_ms"] >= threshold:
            verdict = "stale"
            reasons.append("TTL_EXPIRED")
        cache_epoch = inp["cache_epoch"]
        frame_epoch = inp["frame_epoch"]
        if cache_epoch is not None or frame_epoch is not None:
            if (cache_epoch is not None and cache_epoch < 0) or (
                frame_epoch is not None and frame_epoch < 0
            ):
                verdict = "stale"
                reasons.append("INVALID_EPOCH")
            elif cache_epoch is None or frame_epoch is None:
                verdict = "stale"
                reasons.append("EPOCH_MISMATCH")
            elif cache_epoch > frame_epoch:
                verdict = "stale"
                reasons.append("OUT_OF_ORDER_EPOCH")
            elif cache_epoch < frame_epoch:
                verdict = "stale"
                reasons.append("STALE_EPOCH")
        if not reasons:
            reasons.append("FRESH")

    return {
        "ok": True,
        "backend": "stdlib_fallback",
        "read_only": True,
        "fallback_reason": None,
        "cache_key": cache_key,
        "verdict": verdict,
        "reason_codes": reasons,
        "is_fresh": verdict == "hit",
        "age_ms": inp["age_ms"],
    }


def _with_fallback_reason(result: dict[str, Any], reason: str) -> dict[str, Any]:
    result["fallback_reason"] = reason
    result["read_only"] = True
    return result


def evaluate_uia_cache(
    raw_input: dict[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate UIA perception cache freshness via native Blood binary or stdlib fallback."""
    bin_path = find_uia_cache_binary(binary_path)
    if bin_path is None:
        return _with_fallback_reason(evaluate_uia_cache_stdlib(raw_input), "binary_not_found")

    if isinstance(raw_input, dict):
        try:
            stdin_text = json.dumps(_normalize_payload(raw_input))
        except (TypeError, ValueError):
            return _fail_safe_miss("MALFORMED_INPUT", backend="native_blood_s0")
    elif isinstance(raw_input, bytes):
        stdin_text = raw_input.decode("utf-8", errors="replace")
    elif isinstance(raw_input, str):
        stdin_text = raw_input
    else:
        return _fail_safe_miss("MALFORMED_INPUT", backend="native_blood_s0")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [str(bin_path), "eval"],
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return _with_fallback_reason(evaluate_uia_cache_stdlib(raw_input), "subprocess_error")

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return _with_fallback_reason(evaluate_uia_cache_stdlib(raw_input), "empty_stdout")
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        return _with_fallback_reason(evaluate_uia_cache_stdlib(raw_input), "invalid_json")
    if not isinstance(result, dict) or "verdict" not in result:
        return _with_fallback_reason(evaluate_uia_cache_stdlib(raw_input), "invalid_schema")
    result.setdefault("read_only", True)
    result.setdefault("fallback_reason", None)
    return result


def create_uia_readonly_snapshot_cache(
    *,
    default_ttl_ms: int = DEFAULT_TTL_MS,
    estimated_capture_cost_usd: float = 0.002,
    clock_ms: Any | None = None,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> Any:
    """Create a strictly read-only UIA perception snapshot cache wired to this bridge."""
    from fractalpus.world_fabric.uia_readonly_snapshot_cache import (
        UIAReadOnlySnapshotCache,
    )

    return UIAReadOnlySnapshotCache(
        default_ttl_ms=default_ttl_ms,
        estimated_capture_cost_usd=estimated_capture_cost_usd,
        clock_ms=clock_ms,
        binary_path=str(binary_path) if binary_path is not None else None,
        timeout_s=timeout_s,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: reads JSON from stdin (or ``--health`` / ``--version``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--version", "-V", "version"):
        sys.stdout.write("uia_cache_s0_bridge 0.1.0\n")
        return 0
    if args and args[0] in ("--health", "health"):
        bin_path = find_uia_cache_binary()
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "backend": "native_blood_s0" if bin_path else "stdlib_fallback",
                    "binary_found": bin_path is not None,
                }
            )
            + "\n"
        )
        return 0

    raw = sys.stdin.read()
    verdict = evaluate_uia_cache(raw)
    sys.stdout.write(json.dumps(verdict) + "\n")
    return 0 if verdict.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
