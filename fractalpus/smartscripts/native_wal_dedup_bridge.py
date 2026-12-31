# cli-only-intentional: reason=standalone WAL dedup CLI/bridge pending Phase 2 runtime seam cutover expiry=2027-06-30
"""Bridge to the native Blood S0 ``wal_dedup_s0`` WAL deduplicator & digest verifier.

Pure Python 3.10+ stdlib with deterministic pure-Python parity fallback.
Every subprocess invocation uses ``windows_silent_subprocess_kwargs()`` to avoid
console window flashes on Windows.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "WAL_DEDUP_S0_DISABLE_ENV",
    "WAL_DEDUP_S0_ENV_VAR",
    "compute_wal_digest",
    "dedup_and_verify_wal_events",
    "dedup_and_verify_wal_file",
    "main",
    "resolve_wal_dedup_s0_binary",
]

WAL_DEDUP_S0_ENV_VAR = "FRACTALPUS_WAL_DEDUP_S0_BIN"
WAL_DEDUP_S0_DISABLE_ENV = "FRACTALPUS_WAL_DEDUP_S0_DISABLE"

_FNV1A_64_OFFSET = 14695981039346656037
_FNV1A_64_PRIME = 1099511628211
_UINT64_MASK = (1 << 64) - 1
_NATIVE_TIMEOUT_SECONDS = 5.0
_VERSION = "0.1.0"


def resolve_wal_dedup_s0_binary(
    binary_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve the native ``wal_dedup_s0`` executable if available."""
    if binary_path is not None:
        candidate = Path(binary_path)
        if candidate.is_file():
            return candidate
        return None

    env_val = os.environ.get(WAL_DEDUP_S0_ENV_VAR, "").strip()
    if env_val:
        candidate = Path(env_val)
        if candidate.is_file():
            return candidate

    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    crate_root = root / "fractalpus-native" / "wal_dedup_s0"
    exe_names = (
        ("wal_dedup_s0.exe", "wal_dedup_s0")
        if os.name == "nt"
        else ("wal_dedup_s0", "wal_dedup_s0.exe")
    )
    for rel_dir in (Path("target") / "release", Path("build"), Path("target"), Path(".")):
        for exe_name in exe_names:
            candidate = crate_root / rel_dir / exe_name
            if candidate.is_file():
                return candidate
    return None


def compute_wal_digest(event_id: str, payload: str) -> str:
    """Compute the deterministic FNV-1a 64-bit hex digest matching ``wal_dedup_s0``."""
    data = f"{event_id}\n{payload}".encode()
    h = _FNV1A_64_OFFSET
    for byte in data:
        h ^= byte
        h = (h * _FNV1A_64_PRIME) & _UINT64_MASK
    return f"{h:016x}"


def _invoke_native_wal_dedup(
    binary: Path,
    request: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Invoke ``wal_dedup_s0`` via stdin JSON."""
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
    if not isinstance(parsed.get("ok"), bool) or not isinstance(parsed.get("valid"), bool):
        return None, "malformed_output"
    if not isinstance(parsed.get("events"), list):
        return None, "malformed_output"
    if proc.returncode != 0 and parsed["valid"]:
        return None, "malformed_output"
    return parsed, "ok"


def _normalize_event(raw: Any) -> tuple[dict[str, str] | None, bool]:
    if not isinstance(raw, Mapping):
        return None, False
    event_id = raw.get("event_id")
    payload = raw.get("payload", "")
    digest = raw.get("digest", "")
    if not isinstance(event_id, str) or not event_id:
        return None, False
    if not isinstance(payload, str):
        payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if not isinstance(digest, str):
        return None, False
    return {"event_id": event_id, "payload": payload, "digest": digest}, True


def dedup_and_verify_wal_events(
    events: Sequence[Any],
    *,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Deduplicate WAL events preserving first-seen order and verify digests."""
    started_at = time.perf_counter()

    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        return {
            "ok": False,
            "valid": False,
            "backend": "python_fallback",
            "engine": "wal_dedup_s0",
            "used_native": False,
            "fallback_reason": "non_sequence_input",
            "total_input": 0,
            "unique_count": 0,
            "duplicates_removed": 0,
            "mismatch_count": 0,
            "conflict_count": 0,
            "malformed_count": 1,
            "events": [],
            "elapsed_ms": round((time.perf_counter() - started_at) * 1000.0, 3),
        }

    normalized: list[dict[str, str]] = []
    pre_malformed = 0
    for item in events:
        norm, ok = _normalize_event(item)
        if ok and norm is not None:
            normalized.append(norm)
        else:
            pre_malformed += 1

    fallback_reason = ""
    disabled = os.environ.get(WAL_DEDUP_S0_DISABLE_ENV, "").strip() == "1"
    if not prefer_native:
        fallback_reason = "prefer_native_false"
    elif disabled:
        fallback_reason = "native_disabled"
    else:
        binary = resolve_wal_dedup_s0_binary(native_bin)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            request = {"op": "dedup_verify", "events": normalized}
            native_res, status = _invoke_native_wal_dedup(binary, request)
            if status == "ok" and native_res is not None:
                malformed_total = int(native_res.get("malformed_count", 0)) + pre_malformed
                mismatch_total = int(native_res.get("mismatch_count", 0))
                conflict_total = int(native_res.get("conflict_count", 0))
                is_valid = (
                    bool(native_res["valid"])
                    and malformed_total == 0
                    and mismatch_total == 0
                    and conflict_total == 0
                )
                return {
                    "ok": bool(native_res["ok"]),
                    "valid": is_valid,
                    "backend": "native_blood_s0",
                    "engine": "wal_dedup_s0",
                    "used_native": True,
                    "fallback_reason": "",
                    "total_input": len(events),
                    "unique_count": len(native_res["events"]),
                    "duplicates_removed": int(native_res.get("duplicates_removed", 0)),
                    "mismatch_count": mismatch_total,
                    "conflict_count": conflict_total,
                    "malformed_count": malformed_total,
                    "events": native_res["events"],
                    "elapsed_ms": round((time.perf_counter() - started_at) * 1000.0, 3),
                }
            if status == "malformed_output":
                return {
                    "ok": False,
                    "valid": False,
                    "backend": "native_blood_s0",
                    "engine": "wal_dedup_s0",
                    "used_native": True,
                    "fallback_reason": "malformed_native_output",
                    "total_input": len(events),
                    "unique_count": 0,
                    "duplicates_removed": 0,
                    "mismatch_count": 0,
                    "conflict_count": 0,
                    "malformed_count": pre_malformed,
                    "events": [],
                    "elapsed_ms": round((time.perf_counter() - started_at) * 1000.0, 3),
                }
            fallback_reason = "native_exec_error"

    seen: dict[str, str] = {}
    kept: list[dict[str, str]] = []
    duplicates_removed = 0
    mismatch_count = 0
    conflict_count = 0
    malformed_count = pre_malformed

    for ev in normalized:
        event_id = ev["event_id"]
        payload = ev["payload"]
        provided_digest = ev["digest"]
        expected_digest = compute_wal_digest(event_id, payload)
        if provided_digest and provided_digest != expected_digest:
            mismatch_count += 1
            continue
        if event_id in seen:
            if seen[event_id] != expected_digest:
                conflict_count += 1
            else:
                duplicates_removed += 1
        else:
            seen[event_id] = expected_digest
            kept.append(
                {
                    "event_id": event_id,
                    "payload": payload,
                    "digest": expected_digest,
                }
            )

    is_valid = mismatch_count == 0 and conflict_count == 0 and malformed_count == 0
    return {
        "ok": True,
        "valid": is_valid,
        "backend": "python_fallback",
        "engine": "wal_dedup_s0",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "total_input": len(events),
        "unique_count": len(kept),
        "duplicates_removed": duplicates_removed,
        "mismatch_count": mismatch_count,
        "conflict_count": conflict_count,
        "malformed_count": malformed_count,
        "events": kept,
        "elapsed_ms": round((time.perf_counter() - started_at) * 1000.0, 3),
    }


def dedup_and_verify_wal_file(
    path: Path | str,
    *,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Load a JSON array or JSONL WAL file and deduplicate/verify its events."""
    target = Path(path)
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {
            "ok": False,
            "valid": False,
            "backend": "python_fallback",
            "engine": "wal_dedup_s0",
            "used_native": False,
            "fallback_reason": "file_read_error",
            "total_input": 0,
            "unique_count": 0,
            "duplicates_removed": 0,
            "mismatch_count": 0,
            "conflict_count": 0,
            "malformed_count": 1,
            "events": [],
            "elapsed_ms": 0.0,
        }

    stripped = raw_text.strip()
    if not stripped:
        return dedup_and_verify_wal_events([], prefer_native=prefer_native, native_bin=native_bin)

    events: list[Any] = []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            events = parsed
        elif isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
            events = parsed["events"]
        else:
            events = [parsed]
    except json.JSONDecodeError:
        for line in stripped.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            try:
                events.append(json.loads(line_s))
            except json.JSONDecodeError:
                events.append(None)

    return dedup_and_verify_wal_events(
        events,
        prefer_native=prefer_native,
        native_bin=native_bin,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Live CLI entrypoint for ``wal_dedup_s0`` bridge."""
    parser = argparse.ArgumentParser(
        prog="wal_dedup_s0",
        description="Deduplicate and digest-verify WAL events (Blood S0 with Python fallback).",
    )
    parser.add_argument("--version", action="store_true", help="Print bridge version and exit.")
    parser.add_argument("--self-test", action="store_true", help="Run a quick self-test and emit JSON.")
    parser.add_argument("--input", type=str, default="", help="Path to JSON/JSONL WAL file.")
    parser.add_argument("--no-native", action="store_true", help="Force pure-Python fallback.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.version:
        sys.stdout.write(f"wal_dedup_s0 {_VERSION}\n")
        return 0

    if args.self_test:
        sample = [
            {"event_id": "e1", "payload": "ok", "digest": compute_wal_digest("e1", "ok")},
            {"event_id": "e1", "payload": "ok", "digest": compute_wal_digest("e1", "ok")},
        ]
        res = dedup_and_verify_wal_events(sample, prefer_native=not args.no_native)
        sys.stdout.write(json.dumps(res, separators=(",", ":")) + "\n")
        return 0 if res.get("ok") and res.get("valid") else 1

    if args.input:
        res = dedup_and_verify_wal_file(args.input, prefer_native=not args.no_native)
        sys.stdout.write(json.dumps(res, separators=(",", ":")) + "\n")
        return 0 if res.get("ok") and res.get("valid") else 1

    raw = sys.stdin.read().strip()
    if not raw:
        sys.stdout.write(json.dumps({"ok": False, "error": "empty stdin"}) + "\n")
        return 1
    try:
        parsed = json.loads(raw)
        events = parsed["events"] if isinstance(parsed, dict) and "events" in parsed else parsed
    except (json.JSONDecodeError, ValueError):
        sys.stdout.write(json.dumps({"ok": False, "error": "invalid json"}) + "\n")
        return 1
    res = dedup_and_verify_wal_events(events, prefer_native=not args.no_native)
    sys.stdout.write(json.dumps(res, separators=(",", ":")) + "\n")
    return 0 if res.get("ok") and res.get("valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
