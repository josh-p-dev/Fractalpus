# cli-only-intentional: reason=pre-existing autopilot IPC bridge re-checked by deferring top-level CLI import in autopilot_ipc_cmd.py (#5694) expiry=2027-03-31
"""Blood S0 autopilot IPC bridge with fail-closed pure-Python parity fallback."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

FRAME_MAGIC = "FP_HB_V1"
_FNV1A64_OFFSET_BASIS = 14695981039346656037
_FNV1A64_PRIME = 1099511628211
_FNV1A64_MASK = 0xFFFFFFFFFFFFFFFF
_INVALID_FIELD_CHARS = ("|", "\n", "\r")
_NATIVE_TIMEOUT_SECONDS = 5.0


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _query_available_ram_mb() -> int | None:
    """Query currently available physical RAM in MiB via OS telemetry."""
    if sys.platform == "win32":
        try:
            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys // (1024 * 1024))
        except (AttributeError, OSError, ValueError):
            return None
        return None

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.is_file():
        try:
            for line in proc_meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(int(parts[1]) // 1024)
        except (OSError, ValueError):
            return None

    if hasattr(os, "sysconf"):
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            avail_pages = os.sysconf("SC_AVPHYS_PAGES")
            if page_size > 0 and avail_pages >= 0:
                return int((page_size * avail_pages) // (1024 * 1024))
        except (ValueError, OSError):
            return None

    return None


def compute_dynamic_tick_budget(per_worker_mb: int = 128) -> dict[str, Any]:
    """Compute dynamic tick concurrency and batch limit from live OS telemetry."""
    effective_per_worker_mb = max(1, int(per_worker_mb))
    cpu_count = os.cpu_count() or 1
    ram_available_mb = _query_available_ram_mb()

    if ram_available_mb is not None:
        ram_workers = max(1, ram_available_mb // effective_per_worker_mb)
        recommended_concurrency = max(1, min(cpu_count, ram_workers))
        source = "os_telemetry"
    else:
        recommended_concurrency = max(1, cpu_count)
        source = "cpu_only_fallback"

    batch_limit = max(1, recommended_concurrency * 2)
    return {
        "cpu_count": cpu_count,
        "ram_available_mb": ram_available_mb,
        "per_worker_mb": effective_per_worker_mb,
        "recommended_concurrency": recommended_concurrency,
        "batch_limit": batch_limit,
        "source": source,
    }


def locate_autopilot_ipc_binary(repo_root: Path | None = None) -> Path | None:
    """Locate the native Blood S0 ``autopilot_ipc`` binary if installed."""
    env_bin = os.environ.get("FRACTALPUS_AUTOPILOT_IPC_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    exe_suffix = ".exe" if sys.platform == "win32" else ""
    binary_name = f"autopilot_ipc{exe_suffix}"
    rel_candidates = (
        Path(".ops") / "bin" / binary_name,
        Path("fractalpus-native") / "autopilot_ipc" / "target" / "release" / binary_name,
        Path("fractalpus-native") / "autopilot_ipc" / "target" / "debug" / binary_name,
        Path("fractalpus-native") / "autopilot_ipc" / "build" / binary_name,
        Path("fractalpus-native") / "autopilot_ipc" / binary_name,
    )
    for rel_path in rel_candidates:
        candidate = root / rel_path
        if candidate.is_file():
            return candidate

    found = shutil.which("autopilot_ipc")
    if found:
        candidate = Path(found)
        if candidate.is_file():
            return candidate

    return None


def fnv1a64_hex(data: bytes) -> str:
    """Compute FNV-1a 64-bit checksum formatted as 16-char lowercase hex."""
    h = _FNV1A64_OFFSET_BASIS
    for byte in data:
        h ^= byte
        h = (h * _FNV1A64_PRIME) & _FNV1A64_MASK
    return f"{h:016x}"


def _run_native_json(bin_path: Path, args: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    """Invoke native binary and parse JSON output fail-closed."""
    try:
        proc = subprocess.run(
            [str(bin_path), *args],
            capture_output=True,
            text=True,
            timeout=_NATIVE_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}"

    if proc.returncode != 0:
        return None, f"native_exit_{proc.returncode}"

    raw = proc.stdout.strip()
    if not raw:
        return None, "native_empty_output"

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None, "native_invalid_json"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    parsed["backend"] = "blood_native"
    parsed["binary_path"] = str(bin_path)
    return parsed, None


def _has_invalid_field_chars(value: str) -> bool:
    return any(ch in value for ch in _INVALID_FIELD_CHARS)


def encode_heartbeat_frame(
    *,
    seq: int,
    ts_ms: int,
    worker_id: str,
    state: str,
    payload: str = "",
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Encode a heartbeat frame using Blood S0 native binary or Python parity fallback."""
    if (
        _has_invalid_field_chars(worker_id)
        or _has_invalid_field_chars(state)
        or _has_invalid_field_chars(payload)
    ):
        return {
            "ok": False,
            "error": "invalid_field_chars",
            "backend": "python_fallback",
        }

    fallback_reason = "native_disabled"
    if prefer_native:
        bin_path = locate_autopilot_ipc_binary(repo_root=repo_root)
        if bin_path is None:
            fallback_reason = "binary_not_found"
        else:
            native_res, err = _run_native_json(
                bin_path,
                [
                    "frame-encode",
                    "--seq",
                    str(seq),
                    "--ts-ms",
                    str(ts_ms),
                    "--worker-id",
                    worker_id,
                    "--state",
                    state,
                    "--payload",
                    payload,
                ],
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_failed"

    payload_len = len(payload.encode("utf-8"))
    body = f"{FRAME_MAGIC}|{seq}|{ts_ms}|{worker_id}|{state}|{payload_len}|{payload}"
    checksum = fnv1a64_hex(body.encode("utf-8"))
    frame = f"{body}|{checksum}"
    return {
        "ok": True,
        "frame": frame,
        "checksum": checksum,
        "payload_len": payload_len,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def decode_heartbeat_frame(
    frame: str,
    *,
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Decode and verify a heartbeat frame using Blood S0 native binary or Python fallback."""
    fallback_reason = "native_disabled"
    if prefer_native:
        bin_path = locate_autopilot_ipc_binary(repo_root=repo_root)
        if bin_path is None:
            fallback_reason = "binary_not_found"
        else:
            native_res, err = _run_native_json(bin_path, ["frame-decode", "--frame", frame])
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_failed"

    if not frame:
        return {
            "ok": False,
            "valid": False,
            "error": "truncated",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    parts = frame.split("|")
    if len(parts) < 8:
        return {
            "ok": False,
            "valid": False,
            "error": "truncated",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }
    if len(parts) > 8:
        return {
            "ok": False,
            "valid": False,
            "error": "malformed",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    magic, seq_s, ts_ms_s, worker_id, state, payload_len_s, payload, checksum = parts
    if magic != FRAME_MAGIC:
        return {
            "ok": False,
            "valid": False,
            "error": "bad_magic",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    try:
        seq = int(seq_s)
        ts_ms = int(ts_ms_s)
        payload_len = int(payload_len_s)
    except ValueError:
        return {
            "ok": False,
            "valid": False,
            "error": "malformed",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    if payload_len != len(payload.encode("utf-8")):
        return {
            "ok": False,
            "valid": False,
            "error": "length_mismatch",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    body = "|".join(parts[:7])
    expected_checksum = fnv1a64_hex(body.encode("utf-8"))
    if checksum != expected_checksum:
        return {
            "ok": False,
            "valid": False,
            "error": "checksum_mismatch",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    return {
        "ok": True,
        "valid": True,
        "seq": seq,
        "ts_ms": ts_ms,
        "worker_id": worker_id,
        "state": state,
        "payload_len": payload_len,
        "payload": payload,
        "checksum": checksum,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def schedule_tick(
    *,
    now_ms: int,
    last_tick_ms: int,
    interval_ms: int,
    pending: int,
    batch_limit: int | None = None,
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compute a deterministic autopilot tick dispatch decision."""
    effective_batch_limit = (
        max(1, int(batch_limit))
        if batch_limit is not None
        else compute_dynamic_tick_budget()["batch_limit"]
    )

    fallback_reason = "native_disabled"
    if prefer_native:
        bin_path = locate_autopilot_ipc_binary(repo_root=repo_root)
        if bin_path is None:
            fallback_reason = "binary_not_found"
        else:
            native_res, err = _run_native_json(
                bin_path,
                [
                    "tick",
                    "--now-ms",
                    str(now_ms),
                    "--last-tick-ms",
                    str(last_tick_ms),
                    "--interval-ms",
                    str(interval_ms),
                    "--pending",
                    str(pending),
                    "--batch-limit",
                    str(effective_batch_limit),
                ],
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_failed"

    effective_interval = max(1, interval_ms)
    elapsed = now_ms - last_tick_ms
    due = elapsed >= effective_interval
    pending_clamped = max(0, pending)
    dispatch = min(pending_clamped, effective_batch_limit) if due else 0
    remaining = max(0, pending_clamped - dispatch)
    next_tick_ms = now_ms + effective_interval if due else last_tick_ms + effective_interval

    return {
        "ok": True,
        "due": due,
        "dispatch": dispatch,
        "remaining": remaining,
        "next_tick_ms": next_tick_ms,
        "batch_limit": effective_batch_limit,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def run_ipc_bench(
    *,
    iterations: int = 200,
    batch_limit: int | None = None,
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Benchmark encode + decode + tick IPC round-trips."""
    effective_iterations = max(1, int(iterations))
    effective_batch_limit = (
        max(1, int(batch_limit))
        if batch_limit is not None
        else compute_dynamic_tick_budget()["batch_limit"]
    )

    fallback_reason = "native_disabled"
    if prefer_native:
        bin_path = locate_autopilot_ipc_binary(repo_root=repo_root)
        if bin_path is None:
            fallback_reason = "binary_not_found"
        else:
            native_res, err = _run_native_json(
                bin_path,
                [
                    "bench",
                    "--iterations",
                    str(effective_iterations),
                    "--batch-limit",
                    str(effective_batch_limit),
                ],
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_failed"

    frames_verified = 0
    start_ns = time.perf_counter_ns()
    for i in range(effective_iterations):
        enc = encode_heartbeat_frame(
            seq=i,
            ts_ms=1000 + i,
            worker_id="bench-worker",
            state="alive",
            payload="ok",
            prefer_native=False,
        )
        if enc.get("ok"):
            dec = decode_heartbeat_frame(str(enc["frame"]), prefer_native=False)
            if dec.get("ok") and dec.get("valid"):
                frames_verified += 1
        schedule_tick(
            now_ms=2000 + i,
            last_tick_ms=1000 + i,
            interval_ms=500,
            pending=effective_batch_limit,
            batch_limit=effective_batch_limit,
            prefer_native=False,
        )
    elapsed_us = (time.perf_counter_ns() - start_ns) / 1000.0
    avg_us = elapsed_us / max(1, effective_iterations)
    return {
        "ok": frames_verified == effective_iterations,
        "iterations": effective_iterations,
        "frames_verified": frames_verified,
        "elapsed_us": elapsed_us,
        "avg_us": avg_us,
        "sub_ms": avg_us < 1000.0,
        "batch_limit": effective_batch_limit,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def write_heartbeat_atomic(
    path: Path,
    *,
    seq: int,
    ts_ms: int,
    worker_id: str,
    state: str,
    payload: str = "",
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Encode a heartbeat frame and write it atomically via sibling temp + fsync + replace."""
    encoded = encode_heartbeat_frame(
        seq=seq,
        ts_ms=ts_ms,
        worker_id=worker_id,
        state=state,
        payload=payload,
        prefer_native=prefer_native,
        repo_root=repo_root,
    )
    if not encoded.get("ok"):
        result = dict(encoded)
        result["path"] = str(path)
        return result

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(str(encoded["frame"]))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, target)

    result = dict(encoded)
    result["path"] = str(target)
    return result


def read_heartbeat_verified(
    path: Path,
    *,
    prefer_native: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Read a heartbeat file and verify its frame integrity."""
    target = Path(path)
    if not target.is_file():
        return {"ok": False, "valid": False, "error": "file_not_found", "path": str(target)}

    try:
        raw = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "valid": False, "error": "corrupt_encoding", "path": str(target)}

    frame = raw.rstrip("\r\n")
    result = decode_heartbeat_frame(frame, prefer_native=prefer_native, repo_root=repo_root)
    result["path"] = str(target)
    return result
