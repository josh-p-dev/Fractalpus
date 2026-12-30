"""Native Blood bus-dispatch bridge with deterministic pure-Python fallback.

Wheel-safe module (stdlib + ``fractalpus.*`` imports only; zero ``scripts.*``
dependencies). Discovers the compiled ``bus_dispatch`` Blood binary when
present and falls back honestly to a deterministic pure-Python implementation
when absent, reporting ``"backend": "blood_native"`` vs ``"python_fallback"``.

Dispatch batch sizing is governed strictly by live OS CPU/RAM headroom with
zero invented hard caps.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_ENV_BIN_VAR = "FRACTALPUS_BUS_DISPATCH_BIN"
_ESTIMATED_BYTES_PER_MESSAGE = 4096
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0


def _get_available_ram_bytes() -> int | None:
    """Query live available physical RAM in bytes from the host OS."""
    if sys.platform == "win32":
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

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        try:
            kernel32 = getattr(ctypes, "windll", None)
            if kernel32 is not None and kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys)
        except OSError:
            return None
        return None

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            return None

    if hasattr(os, "sysconf"):
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            avail_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
            if page_size > 0 and avail_pages > 0:
                return page_size * avail_pages
        except (OSError, ValueError, AttributeError):
            return None
    return None


def compute_dynamic_batch_size(requested: int | None = None) -> int:
    """Compute dispatch batch size strictly from live OS CPU/RAM headroom.

    Zero invented caps: if ``requested`` is provided and positive, it is
    honored unless live OS available RAM headroom cannot fit that many
    messages.
    """
    avail_ram = _get_available_ram_bytes()
    ram_budget_msgs: int | None = None
    if avail_ram is not None and avail_ram > 0:
        # Reserve half of currently available RAM as safe working headroom.
        ram_budget_msgs = max(1, (avail_ram // 2) // _ESTIMATED_BYTES_PER_MESSAGE)

    if requested is not None and requested > 0:
        if ram_budget_msgs is not None and requested > ram_budget_msgs:
            return ram_budget_msgs
        return int(requested)

    cpu_count = os.cpu_count() or 1
    # Scale default batch size with live CPU count and available RAM headroom.
    cpu_scaled = cpu_count * 64
    if ram_budget_msgs is not None and cpu_scaled > ram_budget_msgs:
        return ram_budget_msgs
    return max(1, cpu_scaled)


def find_native_binary() -> Path | None:
    """Locate the compiled ``bus_dispatch`` native binary if available."""
    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate
        return None

    rel_candidates = (
        Path("fractalpus-native") / "bus_dispatch" / "target" / "bus_dispatch.exe",
        Path("fractalpus-native") / "bus_dispatch" / "target" / "bus_dispatch",
    )

    search_roots: list[Path] = []
    here = Path(__file__).resolve()
    # fractalpus/bus/blood_dispatch_bridge.py -> repo root is parents[2]
    if len(here.parents) >= 3:
        search_roots.append(here.parents[2])
    cwd = Path.cwd()
    if cwd not in search_roots:
        search_roots.append(cwd)

    for root in search_roots:
        for rel in rel_candidates:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def _invoke_native(
    binary: Path,
    args: list[str],
    *,
    stdin_payload: str | None = None,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> tuple[dict[str, Any] | None, str | None]:
    """Execute the native binary and parse its JSON stdout."""
    try:
        proc = subprocess.run(
            [str(binary), *args],
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error: {type(exc).__name__}: {exc}"

    if proc.returncode != 0:
        err_snip = (proc.stderr or proc.stdout or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}): {err_snip}"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None, "native_empty_stdout"

    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return None, f"native_invalid_json: {exc}"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    parsed["backend"] = "blood_native"
    parsed["binary_path"] = str(binary)
    return parsed, None


def _card_key(card: dict[str, Any]) -> str:
    raw = card.get("cid")
    if raw is None:
        raw = card.get("id", "")
    return str(raw)


def _message_sort_key(msg: dict[str, Any]) -> tuple[int, int, str]:
    try:
        priority = int(msg.get("priority", 0))
    except (TypeError, ValueError):
        priority = 0
    try:
        seq = int(msg.get("seq", 0))
    except (TypeError, ValueError):
        seq = 0
    msg_id = str(msg.get("id", ""))
    return (-priority, seq, msg_id)


def check_health() -> dict[str, Any]:
    """Check health of the Blood bus_dispatch engine or pure-Python fallback."""
    binary = find_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        native_res, err = _invoke_native(binary, ["health"])
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    return {
        "ok": True,
        "package": "bus_dispatch",
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def index_cards(
    cards: list[dict[str, Any]],
    lookup_cid: str | None = None,
) -> dict[str, Any]:
    """Build an atomic card index and optionally look up ``lookup_cid``."""
    binary = find_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        cli_args = ["index-cards"]
        if lookup_cid is not None:
            cli_args.extend(["--lookup", str(lookup_cid)])
        native_res, err = _invoke_native(
            binary,
            cli_args,
            stdin_payload=json.dumps(cards),
        )
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    t0 = time.perf_counter_ns()
    index: dict[str, dict[str, Any]] = {}
    for card in cards:
        if isinstance(card, dict):
            key = _card_key(card)
            if key:
                index[key] = card
    target_cid = str(lookup_cid) if lookup_cid is not None else ""
    lookup_found = bool(target_cid) and (target_cid in index)
    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)

    return {
        "ok": True,
        "indexed_count": len(index),
        "lookup_found": lookup_found,
        "lookup_cid": target_cid,
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def route_inbox(
    messages: list[dict[str, Any]],
    batch_size: int | None = None,
) -> dict[str, Any]:
    """Route inbox messages ordered by ``priority DESC, seq ASC, id ASC``."""
    effective_batch = compute_dynamic_batch_size(batch_size)
    binary = find_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        cli_args = ["route-inbox", "--batch-size", str(effective_batch)]
        native_res, err = _invoke_native(
            binary,
            cli_args,
            stdin_payload=json.dumps(messages),
        )
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    t0 = time.perf_counter_ns()
    valid_msgs = [m for m in messages if isinstance(m, dict)]
    ordered = sorted(valid_msgs, key=_message_sort_key)
    routed = ordered[:effective_batch]
    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)

    return {
        "ok": True,
        "total_messages": len(valid_msgs),
        "routed_count": len(routed),
        "batch_size": effective_batch,
        "routed": routed,
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def run_dispatch_benchmark(count: int = 256, iterations: int = 50) -> dict[str, Any]:
    """Benchmark atomic card lookup and priority inbox routing."""
    safe_count = max(1, int(count))
    safe_iterations = max(1, int(iterations))

    binary = find_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        cli_args = [
            "bench",
            "--count",
            str(safe_count),
            "--iterations",
            str(safe_iterations),
        ]
        native_res, err = _invoke_native(binary, cli_args)
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    cards = [
        {"cid": f"card-{i:04d}", "owner": f"worker-{i % 8}", "state": "active"}
        for i in range(safe_count)
    ]
    index = {c["cid"]: c for c in cards}
    target_cid = f"card-{safe_count // 2:04d}"

    messages = [
        {
            "id": f"msg-{i:04d}",
            "priority": (i * 7) % 10,
            "seq": safe_count - i,
        }
        for i in range(safe_count)
    ]

    t_lookup_start = time.perf_counter_ns()
    for _ in range(safe_iterations):
        _ = index.get(target_cid)
    lookup_total_ns = time.perf_counter_ns() - t_lookup_start
    avg_lookup_us = (lookup_total_ns / safe_iterations) / 1000.0

    t_route_start = time.perf_counter_ns()
    for _ in range(safe_iterations):
        _ = sorted(messages, key=_message_sort_key)
    route_total_ns = time.perf_counter_ns() - t_route_start
    avg_route_us = (route_total_ns / safe_iterations) / 1000.0

    sub_ms = avg_lookup_us < 1000.0 and avg_route_us < 1000.0

    return {
        "ok": True,
        "count": safe_count,
        "iterations": safe_iterations,
        "avg_lookup_us": round(avg_lookup_us, 3),
        "avg_route_us": round(avg_route_us, 3),
        "sub_ms": sub_ms,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


__all__ = [
    "check_health",
    "compute_dynamic_batch_size",
    "find_native_binary",
    "index_cards",
    "route_inbox",
    "run_dispatch_benchmark",
]
