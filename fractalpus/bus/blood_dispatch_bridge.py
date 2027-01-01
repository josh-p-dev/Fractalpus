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

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_BUS_DISPATCH_BIN"
_ROUTER_ENV_BIN_VAR = "FRACTALPUS_BUS_ROUTER_S0_BIN"
_DIFF_SCOPE_ENV_BIN_VAR = "FRACTALPUS_DIFF_SCOPE_S0_BIN"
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


def find_router_native_binary() -> Path | None:
    """Locate the compiled ``bus_router_s0`` native binary if available."""
    env_override = os.environ.get(_ROUTER_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate
        return None

    rel_candidates = (
        Path("fractalpus-native") / "bus_router_s0" / "target" / "bus_router_s0.exe",
        Path("fractalpus-native") / "bus_router_s0" / "target" / "bus_router_s0",
    )

    search_roots: list[Path] = []
    here = Path(__file__).resolve()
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
            **windows_silent_subprocess_kwargs(),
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


def _normalize_glob(raw: str) -> str:
    """Normalize a glob/path string: ``\\`` -> ``/``, strip leading ``./`` and trailing ``/``."""
    s = str(raw).strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    return s


def _strip_glob_wildcard_suffix(norm: str) -> str:
    """Strip trailing ``/**``, ``/*``, ``*``, and ``/`` to obtain a directory/base prefix."""
    s = norm
    while True:
        if s.endswith("/**"):
            s = s[:-3]
        elif s.endswith("/*"):
            s = s[:-2]
        elif s.endswith(("*", "/")):
            s = s[:-1]
        else:
            break
    return s


def _globs_overlap(raw_a: str, raw_b: str) -> bool:
    """Return True if two normalized globs/paths overlap at exact or ``/`` directory boundary."""
    a = _normalize_glob(raw_a)
    b = _normalize_glob(raw_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if a in ("*", "**") or b in ("*", "**"):
        return True
    pa = _strip_glob_wildcard_suffix(a)
    pb = _strip_glob_wildcard_suffix(b)
    if not pa or not pb:
        return True
    if pa == pb:
        return True
    return bool(pa.startswith(pb + "/") or pb.startswith(pa + "/"))


def route_launch(
    slot: str,
    *,
    level: str = "L3",
    coupled: bool = False,
    disjoint: bool = True,
    fast_spawn_eligible: bool = True,
    owned_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Route a launch request to ``four_tier``, ``fast_spawn``, or ``sniper``."""
    globs = [str(g) for g in (owned_globs or [])]
    payload = {
        "slot": str(slot),
        "level": str(level),
        "coupled": bool(coupled),
        "disjoint": bool(disjoint),
        "fast_spawn_eligible": bool(fast_spawn_eligible),
        "owned_globs": globs,
    }

    binary = find_router_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        native_res, err = _invoke_native(
            binary,
            ["route-launch"],
            stdin_payload=json.dumps(payload),
        )
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    t0 = time.perf_counter_ns()
    if coupled or not disjoint:
        route = "four_tier"
        reason = "coupled_or_non_disjoint"
    elif fast_spawn_eligible:
        route = "fast_spawn"
        reason = "disjoint_fast_spawn_eligible"
    else:
        route = "sniper"
        reason = "isolated_disjoint_sniper"
    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)

    return {
        "ok": True,
        "slot": str(slot),
        "route": route,
        "reason": reason,
        "glob_count": len(globs),
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def reserve_slot(
    slot: str,
    owned_globs: list[str] | None = None,
    active_reservations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reserve a slot and its owned globs against active reservations."""
    slot_str = str(slot)
    globs = [str(g) for g in (owned_globs or [])]
    active_list: list[dict[str, Any]] = []
    for item in active_reservations or []:
        if isinstance(item, dict):
            active_list.append(
                {
                    "slot": str(item.get("slot", "")),
                    "owned_globs": [str(g) for g in (item.get("owned_globs") or [])],
                }
            )

    payload = {
        "slot": slot_str,
        "owned_globs": globs,
        "active_reservations": active_list,
    }

    binary = find_router_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        native_res, err = _invoke_native(
            binary,
            ["reserve-slot"],
            stdin_payload=json.dumps(payload),
        )
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    t0 = time.perf_counter_ns()
    conflicts: list[dict[str, str]] = []
    for existing in active_list:
        existing_slot = existing["slot"]
        if existing_slot == slot_str:
            conflicts.append(
                {
                    "slot": existing_slot,
                    "conflict_kind": "duplicate_slot",
                    "requested_glob": "",
                    "existing_glob": "",
                }
            )
        for req_glob in globs:
            for ext_glob in existing["owned_globs"]:
                if _globs_overlap(req_glob, ext_glob):
                    conflicts.append(
                        {
                            "slot": existing_slot,
                            "conflict_kind": "glob_overlap",
                            "requested_glob": req_glob,
                            "existing_glob": ext_glob,
                        }
                    )
    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)

    return {
        "ok": True,
        "reserved": len(conflicts) == 0,
        "slot": slot_str,
        "conflicts": conflicts,
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def check_disjoint_wave(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify pairwise slot and glob disjointness across a wave of tasks."""
    normalized_tasks: list[dict[str, Any]] = []
    for task in tasks or []:
        if isinstance(task, dict):
            normalized_tasks.append(
                {
                    "slot": str(task.get("slot", "")),
                    "owned_globs": [str(g) for g in (task.get("owned_globs") or [])],
                }
            )

    payload = {"tasks": normalized_tasks}

    binary = find_router_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        native_res, err = _invoke_native(
            binary,
            ["check-disjoint-wave"],
            stdin_payload=json.dumps(payload),
        )
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    t0 = time.perf_counter_ns()
    conflicts: list[dict[str, str]] = []
    n = len(normalized_tasks)
    for i in range(n):
        task_a = normalized_tasks[i]
        slot_a = task_a["slot"]
        globs_a = task_a["owned_globs"]
        for j in range(i + 1, n):
            task_b = normalized_tasks[j]
            slot_b = task_b["slot"]
            globs_b = task_b["owned_globs"]
            if slot_a == slot_b:
                conflicts.append(
                    {
                        "slot_a": slot_a,
                        "slot_b": slot_b,
                        "conflict_kind": "duplicate_slot",
                        "glob_a": "",
                        "glob_b": "",
                    }
                )
            for ga in globs_a:
                for gb in globs_b:
                    if _globs_overlap(ga, gb):
                        conflicts.append(
                            {
                                "slot_a": slot_a,
                                "slot_b": slot_b,
                                "conflict_kind": "glob_overlap",
                                "glob_a": ga,
                                "glob_b": gb,
                            }
                        )
    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)

    return {
        "ok": True,
        "disjoint": len(conflicts) == 0,
        "task_count": n,
        "conflicts": conflicts,
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def arbitrate_fast_spawn(
    slot: str,
    *,
    level: str = "L3",
    daemon_alive: bool = False,
    pool_available: bool = False,
    worktree_ready: bool = False,
    allow_synthetic: bool = False,
    fast_spawn_enabled: bool = True,
) -> dict[str, Any]:
    """Arbitrate the optimal fast-spawn dispatch target for a slot."""
    payload = {
        "slot": str(slot),
        "level": str(level),
        "daemon_alive": bool(daemon_alive),
        "pool_available": bool(pool_available),
        "worktree_ready": bool(worktree_ready),
        "allow_synthetic": bool(allow_synthetic),
        "fast_spawn_enabled": bool(fast_spawn_enabled),
    }

    binary = find_router_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        native_res, err = _invoke_native(
            binary,
            ["arbitrate-fast-spawn"],
            stdin_payload=json.dumps(payload),
        )
        if native_res is not None:
            return native_res
        fallback_reason = err or "native_invocation_failed"

    t0 = time.perf_counter_ns()
    norm_level = str(level).strip().lower()
    if not fast_spawn_enabled or norm_level == "l0":
        eligible = False
        dispatch_target = "standard_launch"
        reason = "fast_spawn_disabled_or_l0"
    elif daemon_alive:
        eligible = True
        dispatch_target = "daemon"
        reason = "resident_daemon_alive"
    elif pool_available and worktree_ready:
        eligible = True
        dispatch_target = "warm_pool"
        reason = "warm_pool_worktree_ready"
    elif allow_synthetic:
        eligible = True
        dispatch_target = "synthetic_pool"
        reason = "allow_synthetic_enabled"
    else:
        eligible = True
        dispatch_target = "direct_rpc"
        reason = "direct_create_conversation_rpc"
    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)

    return {
        "ok": True,
        "slot": str(slot),
        "eligible": eligible,
        "dispatch_target": dispatch_target,
        "reason": reason,
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
    }


def _extract_subsystem_bucket(raw_glob: str) -> str:
    """Extract the top-level subsystem bucket from a normalized glob or path."""
    norm = _normalize_glob(raw_glob)
    base = _strip_glob_wildcard_suffix(norm)
    if not base:
        return ""
    parts = [p for p in base.split("/") if p and p != "."]
    if not parts:
        return ""
    return parts[0].lower()


def route_sniper_or_four_tier(
    slot: str,
    *,
    owned_globs: list[str] | None = None,
    subsystems: list[str] | None = None,
    coupled: bool = False,
    active_reservations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Route strictly by subsystem coupling & disjoint glob reservation (never file count).

    - Overlapping glob against ``active_reservations`` -> fail closed
      (``ok=False``, ``allowed=False``, ``route="blocked_glob_overlap"``, ``conflicts=[...]``).
    - Cross-subsystem coupled diff (``coupled=True`` or ``len(distinct_subsystems) > 1``) ->
      ``route="four_tier"`` (``is_sniper=False``).
    - Single-subsystem disjoint diff (regardless of file count) ->
      ``route="direct_l3_sniper"`` (``level="L3"``, ``is_sniper=True``, ``role="builder"``).
    """
    t0 = time.perf_counter_ns()
    slot_str = str(slot)
    globs = [str(g) for g in (owned_globs or []) if str(g).strip()]

    if active_reservations:
        res = reserve_slot(
            slot_str,
            owned_globs=globs,
            active_reservations=active_reservations,
        )
        conflicts = list(res.get("conflicts") or [])
        if not res.get("reserved", True) or conflicts:
            elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)
            return {
                "ok": False,
                "allowed": False,
                "slot": slot_str,
                "route": "blocked_glob_overlap",
                "reason": "glob_overlap_with_active_reservation",
                "conflicts": conflicts,
                "glob_count": len(globs),
                "elapsed_us": elapsed_us,
                "backend": res.get("backend", "python_fallback"),
            }

    if subsystems is not None:
        distinct_subsystems = sorted({str(s).strip().lower() for s in subsystems if str(s).strip()})
    else:
        distinct_subsystems = sorted({b for b in (_extract_subsystem_bucket(g) for g in globs) if b})

    elapsed_us = round((time.perf_counter_ns() - t0) / 1000.0, 3)
    if coupled or len(distinct_subsystems) > 1:
        return {
            "ok": True,
            "allowed": True,
            "slot": slot_str,
            "route": "four_tier",
            "reason": "coupled_cross_subsystem",
            "level": "L1",
            "is_sniper": False,
            "role": "coordinator",
            "distinct_subsystems": distinct_subsystems,
            "conflicts": [],
            "glob_count": len(globs),
            "elapsed_us": elapsed_us,
            "backend": "python_fallback",
        }

    return {
        "ok": True,
        "allowed": True,
        "slot": slot_str,
        "route": "direct_l3_sniper",
        "reason": "single_subsystem_disjoint_sniper",
        "level": "L3",
        "is_sniper": True,
        "role": "builder",
        "distinct_subsystems": distinct_subsystems,
        "conflicts": [],
        "glob_count": len(globs),
        "elapsed_us": elapsed_us,
        "backend": "python_fallback",
    }


def find_diff_scope_native_binary() -> Path | None:
    """Locate the compiled ``diff_scope_s0`` native binary if available."""
    env_override = os.environ.get(_DIFF_SCOPE_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate
        return None

    rel_candidates = (
        Path("fractalpus-native") / "diff_scope_s0" / "target" / "diff_scope_s0.exe",
        Path("fractalpus-native") / "diff_scope_s0" / "target" / "diff_scope_s0",
    )

    search_roots: list[Path] = []
    here = Path(__file__).resolve()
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


def _normalize_scope_path(raw: str) -> str:
    """Normalize a path: ``\\`` -> ``/``, collapse slashes, strip leading ``./`` or ``/`` and trailing ``/``."""
    s = str(raw).strip().replace("\\", "/")
    while "//" in s:
        s = s.replace("//", "/")
    while s.startswith(("./", "/")):
        if s.startswith("./"):
            s = s[2:]
        else:
            s = s[1:]
    return s.rstrip("/")


def _classify_scope_path(norm: str) -> str:
    """Classify a normalized path into a single deterministic scope bucket."""
    base = norm.rsplit("/", 1)[-1]
    if (
        norm.startswith(("tests/", "test/"))
        or "/tests/" in norm
        or "/test/" in norm
        or base.startswith("test_")
        or base.endswith(("_test.py", "_tests.blood", "_test.rs"))
    ):
        return "tests"
    if norm.endswith(".blood"):
        return "blood"
    if norm.endswith(".rs") or base in ("Cargo.toml", "Cargo.lock"):
        return "rust"
    if norm.endswith((".py", ".pyi")) or base == "pyproject.toml":
        return "python"
    if norm.startswith("docs/") or "/docs/" in norm or norm.endswith((".md", ".rst", ".txt")):
        return "docs"
    return "other"


def classify_diff_scope(
    changed_paths: list[str],
    *,
    require_native: bool = False,
    verify_parity: bool = True,
) -> dict[str, Any]:
    """Classify changed paths into canonical scope buckets with optional Blood S0 native parity."""
    buckets: dict[str, list[str]] = {
        "blood": [],
        "docs": [],
        "other": [],
        "python": [],
        "rust": [],
        "tests": [],
    }
    for raw in changed_paths:
        norm = _normalize_scope_path(raw)
        if not norm:
            continue
        buckets[_classify_scope_path(norm)].append(norm)

    scopes = [name for name in ("blood", "docs", "other", "python", "rust", "tests") if buckets[name]]
    is_multi_scope = len(scopes) > 1
    primary_scope = "none" if not scopes else (scopes[0] if len(scopes) == 1 else "multi")

    py_result: dict[str, Any] = {
        "ok": True,
        "backend": "python_fallback",
        "scopes": scopes,
        "blood_paths": buckets["blood"],
        "rust_paths": buckets["rust"],
        "python_paths": buckets["python"],
        "docs_paths": buckets["docs"],
        "tests_paths": buckets["tests"],
        "other_paths": buckets["other"],
        "is_multi_scope": is_multi_scope,
        "primary_scope": primary_scope,
    }

    binary = find_diff_scope_native_binary()
    fallback_reason = "native_binary_not_found"
    if binary is not None:
        native_res, err = _invoke_native(
            binary,
            [],
            stdin_payload=json.dumps({"op": "classify_scope", "changed_paths": list(changed_paths)}),
        )
        if native_res is not None:
            if verify_parity:
                parity_keys = (
                    "scopes",
                    "primary_scope",
                    "is_multi_scope",
                    "blood_paths",
                    "rust_paths",
                    "python_paths",
                    "docs_paths",
                    "tests_paths",
                    "other_paths",
                )
                mismatches = [k for k in parity_keys if native_res.get(k) != py_result.get(k)]
                if mismatches:
                    return {
                        **native_res,
                        "ok": False,
                        "error_code": "PARITY_MISMATCH",
                        "parity_ok": False,
                        "mismatched_fields": mismatches,
                        "backend": "blood_native",
                    }
            native_res["parity_ok"] = True
            return native_res
        fallback_reason = err or "native_invocation_failed"

    if require_native:
        return {
            "ok": False,
            "error_code": "NATIVE_UNAVAILABLE",
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
        }

    py_result["fallback_reason"] = fallback_reason
    return py_result


__all__ = [
    "arbitrate_fast_spawn",
    "check_disjoint_wave",
    "check_health",
    "classify_diff_scope",
    "compute_dynamic_batch_size",
    "find_diff_scope_native_binary",
    "find_native_binary",
    "find_router_native_binary",
    "index_cards",
    "reserve_slot",
    "route_inbox",
    "route_launch",
    "route_sniper_or_four_tier",
    "run_dispatch_benchmark",
]
