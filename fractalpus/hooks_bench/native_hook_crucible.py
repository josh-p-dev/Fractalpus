"""Sub-2ms native hook latency crucible and Windows/Linux/macOS parity benchmark.

Measures real wall-clock latency (via ``time.perf_counter_ns()``) against:
1. The warm loopback IPC hook daemon (``hooks/hook_daemon.py``) when reachable.
2. The compiled native binary (``fractalpus-native hooks <subcmd>``) as a direct
   subprocess fallback or when explicitly requested.

If neither backend is available, reports ``status="unavailable"`` honestly with
zero fabricated latency numbers.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_SLA_MS = 2.0
DEFAULT_DIRECT_BINARY_SLA_MS = 10.0

HOOK_EVENTS: tuple[str, ...] = (
    "PreToolUse",
    "PostToolUse",
    "PreInvocation",
    "SessionStart",
    "Stop",
)

EVENT_TO_NATIVE_SUBCMD: dict[str, str] = {
    "PreToolUse": "pre-tool-use",
    "PostToolUse": "post-tool-use",
    "PreInvocation": "pre-invocation",
    "SessionStart": "session-start",
    "Stop": "stop",
}

# Verified against hooks/hook_daemon.py (_EVENT_ALIASES and _dispatch_event_in_process):
# SessionStart is currently handled by fractalpus-native, not hook_daemon.
DAEMON_SUPPORTED_EVENTS: frozenset[str] = frozenset({
    "PreToolUse",
    "PostToolUse",
    "PreInvocation",
})

REQUIRED_PARITY_PLATFORMS: tuple[str, ...] = ("windows", "linux", "darwin")

_PLATFORM_ALIASES: dict[str, str] = {
    "win32": "windows",
    "windows": "windows",
    "nt": "windows",
    "cygwin": "windows",
    "msys": "windows",
    "linux": "linux",
    "linux2": "linux",
    "linux3": "linux",
    "darwin": "darwin",
    "macos": "darwin",
    "osx": "darwin",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_platform(platform_name: str | None = None) -> str:
    """Normalize an OS/platform identifier to ``windows``, ``linux``, or ``darwin``."""
    raw = str(sys.platform if platform_name is None else platform_name).strip().lower()
    return _PLATFORM_ALIASES.get(raw, raw)


def _native_binary_filenames() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("fractalpus-nativew.exe", "fractalpus-native.exe")
    return ("fractalpus-native",)


def _native_binary_filename() -> str:
    return _native_binary_filenames()[0]


def discover_native_binary(repo_root: str | Path | None = None) -> Path | None:
    """Dynamically locate the ``fractalpus-native`` binary without hardcoded paths.

    On Windows, prefers ``fractalpus-nativew.exe`` over ``fractalpus-native.exe``
    when both exist in the same search tier.

    Search order:
    1. ``shutil.which(...)``
    2. ``~/.local/bin/<binary>``
    3. Repo-relative build targets under ``repo_root`` (when provided).
    """
    exe_names = _native_binary_filenames()
    for exe_name in exe_names:
        stem = Path(exe_name).stem
        which_hit = shutil.which(stem)
        if which_hit:
            candidate = Path(which_hit)
            if candidate.is_file():
                return candidate.resolve()

    local_bin_dir = Path.home() / ".local" / "bin"
    for exe_name in exe_names:
        local_bin = local_bin_dir / exe_name
        if local_bin.is_file():
            return local_bin.resolve()

    if repo_root is not None:
        root = Path(repo_root).resolve()
        for rel_dir in (
            Path("fractalpus-native") / "target" / "release",
            Path("fractalpus-native") / "build",
            Path("fractalpus-native") / "target" / "debug",
        ):
            for exe_name in exe_names:
                candidate = root / rel_dir / exe_name
                if candidate.is_file():
                    return candidate.resolve()

    return None


def build_hook_event_payload(
    event_name: str,
    repo_root: str | Path | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Build a realistic valid JSON payload for one of the 5 supported hook events."""
    cwd_str = str(Path(repo_root).resolve()) if repo_root is not None else "."
    if event_name == "PreToolUse":
        payload: dict[str, Any] = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
            "cwd": cwd_str,
        }
    elif event_name == "PostToolUse":
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
            "tool_response": {"content": "ok"},
            "cwd": cwd_str,
        }
    elif event_name == "PreInvocation":
        payload = {
            "hook_event_name": "PreInvocation",
            "prompt": "latency crucible probe",
            "cwd": cwd_str,
        }
    elif event_name == "SessionStart":
        payload = {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": cwd_str,
        }
    elif event_name == "Stop":
        payload = {
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "cwd": cwd_str,
        }
    else:
        supported = ", ".join(HOOK_EVENTS)
        raise ValueError(f"Unsupported hook event {event_name!r}; expected one of: {supported}")

    if overrides:
        payload.update(overrides)
    return payload


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute a linearly interpolated percentile over a non-empty sorted sequence."""
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    pos = (n - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    weight = pos - lo
    return float(sorted_values[lo]) + (float(sorted_values[hi]) - float(sorted_values[lo])) * weight


def compute_latency_stats(samples_ms: Sequence[float]) -> dict[str, Any]:
    """Compute exact latency summary statistics for a sequence of millisecond samples."""
    values = [float(v) for v in samples_ms]
    if not values:
        return {
            "samples": 0,
            "min_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
        }
    ordered = sorted(values)
    n = len(ordered)
    mean_val = sum(ordered) / n
    return {
        "samples": n,
        "min_ms": round(ordered[0], 4),
        "max_ms": round(ordered[-1], 4),
        "mean_ms": round(mean_val, 4),
        "p50_ms": round(_percentile(ordered, 50.0), 4),
        "p95_ms": round(_percentile(ordered, 95.0), 4),
        "p99_ms": round(_percentile(ordered, 99.0), 4),
    }


def _load_hook_daemon() -> Any:
    """Import ``hooks.hook_daemon`` lazily so standalone usage stays lightweight."""
    from hooks import hook_daemon

    return hook_daemon


def _resolve_native_binary(
    repo_root: str | Path | None = None,
    native_bin: str | Path | None = None,
) -> Path | None:
    if native_bin is not None:
        explicit = Path(native_bin)
        return explicit.resolve() if explicit.is_file() else None
    return discover_native_binary(repo_root=repo_root)


def get_hook_bench_status(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    native_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Report current platform, native binary discovery, and hook daemon reachability."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    discovered = _resolve_native_binary(repo_root=root, native_bin=native_bin)
    hook_daemon = _load_hook_daemon()
    ep_path = hook_daemon.resolve_state_path(repo_root=root, state_path=state_path)
    daemon_status = hook_daemon.ping_daemon(repo_root=root, state_path=ep_path)
    daemon_reachable = bool(daemon_status.get("running") and daemon_status.get("ok"))

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "platform": normalize_platform(),
        "repo_root": str(root),
        "native_binary": str(discovered) if discovered is not None else None,
        "native_binary_available": discovered is not None,
        "daemon_reachable": daemon_reachable,
        "daemon_state_path": str(ep_path),
        "daemon_status": daemon_status,
        "supported_events": list(HOOK_EVENTS),
        "daemon_supported_events": sorted(DAEMON_SUPPORTED_EVENTS),
    }


def _benchmark_daemon_events(
    *,
    hook_daemon: Any,
    endpoint: dict[str, Any],
    repo_root: Path,
    iterations: int,
    sla_ms: float,
) -> tuple[dict[str, dict[str, Any]], list[float], list[str]]:
    events_out: dict[str, dict[str, Any]] = {}
    all_samples: list[float] = []
    diagnostics: list[str] = []

    for event_name in HOOK_EVENTS:
        if event_name not in DAEMON_SUPPORTED_EVENTS:
            msg = f"hook_daemon does not implement {event_name} dispatch"
            diagnostics.append(msg)
            events_out[event_name] = {
                "status": "unsupported",
                "sla_passed": None,
                "stats": compute_latency_stats([]),
                "errors": [],
                "note": msg,
            }
            continue

        payload = build_hook_event_payload(event_name, repo_root=repo_root)
        samples: list[float] = []
        errors: list[str] = []

        for _ in range(iterations):
            t0_ns = time.perf_counter_ns()
            try:
                reply, _inner_rtt_ms = hook_daemon._rpc_call(
                    endpoint,
                    {"op": "dispatch", "event": event_name, "payload": payload},
                    timeout_s=5.0,
                    connect_timeout_s=0.5,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            if not isinstance(reply, dict) or not reply.get("ok"):
                errors.append(f"daemon_error: {reply.get('error', 'unknown') if isinstance(reply, dict) else reply!r}")
                continue
            samples.append(elapsed_ms)

        stats = compute_latency_stats(samples)
        all_samples.extend(samples)
        p95 = stats["p95_ms"]
        event_passed = bool(stats["samples"] > 0 and p95 is not None and p95 <= sla_ms and not errors)
        events_out[event_name] = {
            "status": "pass" if event_passed else "fail",
            "sla_passed": event_passed,
            "stats": stats,
            "errors": errors,
        }
        if errors:
            diagnostics.append(f"{event_name} encountered {len(errors)} daemon error(s)")

    return events_out, all_samples, diagnostics


def _benchmark_direct_binary_events(
    *,
    native_path: Path,
    repo_root: Path,
    iterations: int,
    sla_ms: float,
) -> tuple[dict[str, dict[str, Any]], list[float], list[str]]:
    events_out: dict[str, dict[str, Any]] = {}
    all_samples: list[float] = []
    diagnostics: list[str] = []

    for event_name in HOOK_EVENTS:
        subcmd = EVENT_TO_NATIVE_SUBCMD[event_name]
        payload = build_hook_event_payload(event_name, repo_root=repo_root)
        payload_bytes = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        samples: list[float] = []
        errors: list[str] = []

        for _ in range(iterations):
            t0_ns = time.perf_counter_ns()
            try:
                proc = subprocess.run(
                    [str(native_path), "hooks", subcmd],
                    input=payload_bytes,
                    capture_output=True,
                    check=False,
                    timeout=10.0,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            if proc.returncode != 0:
                stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                errors.append(f"exit_{proc.returncode}: {stderr_text or 'non-zero exit'}")
                continue
            samples.append(elapsed_ms)

        stats = compute_latency_stats(samples)
        all_samples.extend(samples)
        p95 = stats["p95_ms"]
        event_passed = bool(stats["samples"] > 0 and p95 is not None and p95 <= sla_ms and not errors)
        events_out[event_name] = {
            "status": "pass" if event_passed else "fail",
            "sla_passed": event_passed,
            "stats": stats,
            "errors": errors,
        }
        if errors:
            diagnostics.append(f"{event_name} encountered {len(errors)} native CLI error(s)")

    return events_out, all_samples, diagnostics


def run_hook_latency_crucible(
    repo_root: str | Path | None = None,
    iterations: int = 10,
    mode: str = "auto",
    sla_ms: float = DEFAULT_SLA_MS,
    state_path: str | Path | None = None,
    native_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Run the native hook latency crucible and emit a structured JSON receipt."""
    if mode not in ("auto", "daemon", "direct_binary"):
        raise ValueError(f"Unsupported crucible mode {mode!r}; expected 'auto', 'daemon', or 'direct_binary'")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError(f"iterations must be a positive integer, got {iterations!r}")
    if isinstance(sla_ms, bool) or not isinstance(sla_ms, (int, float)) or float(sla_ms) <= 0:
        raise ValueError(f"sla_ms must be a positive number, got {sla_ms!r}")

    sla_val = float(sla_ms)
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    native_path = _resolve_native_binary(repo_root=root, native_bin=native_bin)
    hook_daemon = _load_hook_daemon()
    ep_path = hook_daemon.resolve_state_path(repo_root=root, state_path=state_path)
    daemon_status = hook_daemon.ping_daemon(repo_root=root, state_path=ep_path)
    daemon_reachable = bool(daemon_status.get("running") and daemon_status.get("ok"))

    if mode == "daemon":
        effective_mode = "daemon" if daemon_reachable else "unavailable"
    elif mode == "direct_binary":
        effective_mode = "direct_binary" if native_path is not None else "unavailable"
    else:
        if daemon_reachable:
            effective_mode = "daemon"
        elif native_path is not None:
            effective_mode = "direct_binary"
        else:
            effective_mode = "unavailable"

    diagnostics: list[str] = []
    if effective_mode == "unavailable":
        if mode == "daemon":
            diagnostics.append(
                f"hook_daemon is not reachable at {ep_path} ({daemon_status.get('error', 'unavailable')})"
            )
        elif mode == "direct_binary":
            diagnostics.append("fractalpus-native binary was not found")
        else:
            diagnostics.append(
                f"Neither hook_daemon ({ep_path}) nor fractalpus-native binary is available"
            )
        empty_stats = compute_latency_stats([])
        return {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": _utc_now_iso(),
            "platform": normalize_platform(),
            "mode": "unavailable",
            "requested_mode": mode,
            "status": "unavailable",
            "sla_ms": sla_val,
            "sla_passed": None,
            "iterations": iterations,
            "native_binary": str(native_path) if native_path is not None else None,
            "daemon_reachable": daemon_reachable,
            "events": {
                ev: {
                    "status": "unavailable",
                    "sla_passed": None,
                    "stats": dict(empty_stats),
                    "errors": [],
                }
                for ev in HOOK_EVENTS
            },
            "aggregate": empty_stats,
            "diagnostics": diagnostics,
        }

    if effective_mode == "daemon":
        endpoint = hook_daemon.load_endpoint(ep_path)
        if endpoint is None:
            empty_stats = compute_latency_stats([])
            diagnostics.append(f"hook_daemon endpoint disappeared at {ep_path}")
            return {
                "schema_version": SCHEMA_VERSION,
                "timestamp_utc": _utc_now_iso(),
                "platform": normalize_platform(),
                "mode": "unavailable",
                "requested_mode": mode,
                "status": "unavailable",
                "sla_ms": sla_val,
                "sla_passed": None,
                "iterations": iterations,
                "native_binary": str(native_path) if native_path is not None else None,
                "daemon_reachable": False,
                "events": {
                    ev: {
                        "status": "unavailable",
                        "sla_passed": None,
                        "stats": dict(empty_stats),
                        "errors": [],
                    }
                    for ev in HOOK_EVENTS
                },
                "aggregate": empty_stats,
                "diagnostics": diagnostics,
            }
        events_out, all_samples, bench_diags = _benchmark_daemon_events(
            hook_daemon=hook_daemon,
            endpoint=endpoint,
            repo_root=root,
            iterations=iterations,
            sla_ms=sla_val,
        )
        diagnostics.extend(bench_diags)
    else:
        assert native_path is not None
        events_out, all_samples, bench_diags = _benchmark_direct_binary_events(
            native_path=native_path,
            repo_root=root,
            iterations=iterations,
            sla_ms=sla_val,
        )
        diagnostics.extend(bench_diags)
        diagnostics.append(
            "direct_binary mode includes per-invocation OS process spawn overhead; "
            "run against a warm hook_daemon for sub-2ms IPC latency measurement"
        )

    aggregate = compute_latency_stats(all_samples)
    measured_statuses = [
        info["status"]
        for info in events_out.values()
        if info["status"] in ("pass", "fail")
    ]
    agg_p95 = aggregate["p95_ms"]
    sla_passed = bool(
        measured_statuses
        and all(st == "pass" for st in measured_statuses)
        and agg_p95 is not None
        and agg_p95 <= sla_val
    )
    status = "pass" if sla_passed else "fail"

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "platform": normalize_platform(),
        "mode": effective_mode,
        "requested_mode": mode,
        "status": status,
        "sla_ms": sla_val,
        "sla_passed": sla_passed,
        "iterations": iterations,
        "native_binary": str(native_path) if native_path is not None else None,
        "daemon_reachable": daemon_reachable,
        "events": events_out,
        "aggregate": aggregate,
        "diagnostics": diagnostics,
    }


def evaluate_cross_os_parity(
    receipts: Sequence[dict[str, Any]],
    sla_ms: float = DEFAULT_SLA_MS,
    required_platforms: Sequence[str] = REQUIRED_PARITY_PLATFORMS,
) -> dict[str, Any]:
    """Evaluate cross-OS hook latency parity across required platforms."""
    if isinstance(sla_ms, bool) or not isinstance(sla_ms, (int, float)) or float(sla_ms) <= 0:
        raise ValueError(f"sla_ms must be a positive number, got {sla_ms!r}")
    sla_val = float(sla_ms)

    required_norm: list[str] = []
    for plat in required_platforms:
        norm = normalize_platform(plat)
        if norm and norm not in required_norm:
            required_norm.append(norm)

    by_platform: dict[str, dict[str, Any]] = {}
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        norm_plat = normalize_platform(str(receipt.get("platform") or ""))
        if not norm_plat:
            continue
        by_platform[norm_plat] = receipt

    platforms_report: dict[str, dict[str, Any]] = {}
    missing_platforms: list[str] = []
    unavailable_platforms: list[str] = []
    failing_platforms: list[str] = []
    passing_platforms: list[str] = []

    for plat in required_norm:
        receipt = by_platform.get(plat)
        if receipt is None:
            missing_platforms.append(plat)
            platforms_report[plat] = {
                "status": "missing",
                "mode": None,
                "p95_ms": None,
                "sla_passed": False,
            }
            continue

        rec_status = str(receipt.get("status") or "").strip().lower()
        mode_val = receipt.get("mode")
        agg = receipt.get("aggregate") if isinstance(receipt.get("aggregate"), dict) else {}
        p95_raw = agg.get("p95_ms")
        p95_ms = float(p95_raw) if isinstance(p95_raw, (int, float)) and not isinstance(p95_raw, bool) else None

        if rec_status == "unavailable" or mode_val == "unavailable" or p95_ms is None:
            unavailable_platforms.append(plat)
            platforms_report[plat] = {
                "status": "unavailable",
                "mode": mode_val,
                "p95_ms": p95_ms,
                "sla_passed": None,
            }
        elif rec_status == "pass" and p95_ms <= sla_val:
            passing_platforms.append(plat)
            platforms_report[plat] = {
                "status": "pass",
                "mode": mode_val,
                "p95_ms": round(p95_ms, 4),
                "sla_passed": True,
            }
        else:
            failing_platforms.append(plat)
            platforms_report[plat] = {
                "status": "fail",
                "mode": mode_val,
                "p95_ms": round(p95_ms, 4),
                "sla_passed": False,
            }

    parity_passed = bool(
        required_norm
        and not missing_platforms
        and not unavailable_platforms
        and not failing_platforms
        and len(passing_platforms) == len(required_norm)
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "sla_ms": sla_val,
        "required_platforms": required_norm,
        "passing_platforms": passing_platforms,
        "failing_platforms": failing_platforms,
        "unavailable_platforms": unavailable_platforms,
        "missing_platforms": missing_platforms,
        "parity_passed": parity_passed,
        "status": "pass" if parity_passed else "fail",
        "platforms": platforms_report,
    }


_PYTHON_WRAPPER_RE = re.compile(
    r"(?i)(?:^|[\s\"'/\\])(?:python(?:3(?:\.\d+)?)?(?:\.exe)?|py(?:\.exe)?)(?=$|[\s\"'])",
)


def _extract_hook_commands(hooks_data: Any) -> list[tuple[str, str]]:
    """Extract ``(event_name, command)`` pairs from a parsed ``hooks.json`` structure."""
    commands: list[tuple[str, str]] = []
    if not isinstance(hooks_data, dict):
        return commands

    hooks_section = hooks_data.get("hooks", hooks_data)
    if not isinstance(hooks_section, dict):
        return commands

    for event_name, entries in hooks_section.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            nested_hooks = entry.get("hooks")
            if isinstance(nested_hooks, list):
                for hook in nested_hooks:
                    if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                        commands.append((str(event_name), hook["command"]))
            elif isinstance(entry.get("command"), str):
                commands.append((str(event_name), entry["command"]))
    return commands


def audit_hooks_json_zero_python(hooks_json_path: str | Path) -> dict[str, Any]:
    """Audit a ``hooks.json`` file to verify zero Python wrapper commands.

    Detects ``python``, ``python3``, ``python.exe``, ``python -B -c``, and ``py.exe``
    invocations inside hook command strings.
    """
    path = Path(hooks_json_path)
    if not path.is_file():
        return {
            "status": "missing",
            "hooks_json": str(path),
            "total_commands": 0,
            "python_wrapper_count": 0,
            "violations": [],
            "passed": False,
        }

    data = json.loads(path.read_text(encoding="utf-8"))
    commands = _extract_hook_commands(data)
    violations: list[dict[str, str]] = []
    for event_name, cmd in commands:
        if _PYTHON_WRAPPER_RE.search(cmd):
            violations.append({"event": event_name, "command": cmd})

    passed = len(violations) == 0
    return {
        "status": "pass" if passed else "fail",
        "hooks_json": str(path),
        "total_commands": len(commands),
        "python_wrapper_count": len(violations),
        "violations": violations,
        "passed": passed,
    }


def validate_protojson_stdout(stdout_bytes: bytes | str, returncode: int) -> dict[str, Any]:
    """Validate that a native hook invocation returned exit code 0 and a JSON object."""
    if returncode != 0:
        return {
            "valid": False,
            "returncode": returncode,
            "error": f"exit_{returncode}",
            "parsed": None,
        }
    text = stdout_bytes.decode("utf-8", errors="replace") if isinstance(stdout_bytes, (bytes, bytearray)) else stdout_bytes
    stripped = text.strip()
    if not stripped:
        return {
            "valid": False,
            "returncode": returncode,
            "error": "empty_stdout",
            "parsed": None,
        }
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        return {
            "valid": False,
            "returncode": returncode,
            "error": f"invalid_json: {exc.msg}",
            "parsed": None,
        }
    if not isinstance(parsed, dict):
        return {
            "valid": False,
            "returncode": returncode,
            "error": f"expected_json_object_got_{type(parsed).__name__}",
            "parsed": None,
        }
    return {
        "valid": True,
        "returncode": returncode,
        "error": None,
        "parsed": parsed,
    }


def run_zero_python_native_hook_audit(
    *,
    repo_root: str | Path | None = None,
    hooks_json_path: str | Path | None = None,
    iterations: int = 10,
    p95_sla_ms: float = DEFAULT_DIRECT_BINARY_SLA_MS,
    native_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Audit direct-native hook cutover: zero-Python check, protojson, and p95 latency SLA.

    If the native binary is unavailable on disk, returns ``status="unavailable"``
    honestly with zero fabricated latency numbers.
    """
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError(f"iterations must be a positive integer, got {iterations!r}")
    if isinstance(p95_sla_ms, bool) or not isinstance(p95_sla_ms, (int, float)) or float(p95_sla_ms) <= 0:
        raise ValueError(f"p95_sla_ms must be a positive number, got {p95_sla_ms!r}")

    sla_val = float(p95_sla_ms)
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    hooks_audit = audit_hooks_json_zero_python(hooks_json_path) if hooks_json_path is not None else None
    native_path = _resolve_native_binary(repo_root=root, native_bin=native_bin)

    if native_path is None:
        empty_stats = compute_latency_stats([])
        return {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": _utc_now_iso(),
            "platform": normalize_platform(),
            "status": "unavailable",
            "p95_sla_ms": sla_val,
            "sla_passed": None,
            "iterations": iterations,
            "native_binary": None,
            "hooks_json_audit": hooks_audit,
            "events": {
                ev: {
                    "status": "unavailable",
                    "sla_passed": None,
                    "protojson_valid": None,
                    "stats": dict(empty_stats),
                    "errors": [],
                }
                for ev in HOOK_EVENTS
            },
            "aggregate": empty_stats,
            "diagnostics": ["fractalpus-native binary was not found"],
        }

    events_out: dict[str, dict[str, Any]] = {}
    all_samples: list[float] = []
    diagnostics: list[str] = []

    for event_name in HOOK_EVENTS:
        subcmd = EVENT_TO_NATIVE_SUBCMD[event_name]
        payload = build_hook_event_payload(event_name, repo_root=root)
        payload_bytes = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        samples: list[float] = []
        errors: list[str] = []
        proto_ok = True

        for _ in range(iterations):
            t0_ns = time.perf_counter_ns()
            try:
                proc = subprocess.run(
                    [str(native_path), "hooks", subcmd],
                    input=payload_bytes,
                    capture_output=True,
                    check=False,
                    timeout=10.0,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
                proto_ok = False
                continue
            elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            proto = validate_protojson_stdout(proc.stdout or b"", proc.returncode)
            if not proto["valid"]:
                errors.append(f"protojson_error: {proto['error']}")
                proto_ok = False
                continue
            samples.append(elapsed_ms)

        stats = compute_latency_stats(samples)
        all_samples.extend(samples)
        p95 = stats["p95_ms"]
        ev_pass = bool(stats["samples"] > 0 and proto_ok and p95 is not None and p95 <= sla_val and not errors)
        events_out[event_name] = {
            "status": "pass" if ev_pass else "fail",
            "sla_passed": bool(stats["samples"] > 0 and p95 is not None and p95 <= sla_val),
            "protojson_valid": proto_ok and stats["samples"] > 0,
            "stats": stats,
            "errors": errors,
        }
        if errors:
            diagnostics.append(f"{event_name} encountered {len(errors)} error(s)")

    aggregate = compute_latency_stats(all_samples)
    agg_p95 = aggregate["p95_ms"]
    all_events_pass = all(info["status"] == "pass" for info in events_out.values())
    hooks_ok = True if hooks_audit is None else bool(hooks_audit.get("passed"))
    sla_passed = bool(agg_p95 is not None and agg_p95 <= sla_val and all_events_pass)
    overall_pass = bool(sla_passed and hooks_ok)

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "platform": normalize_platform(),
        "status": "pass" if overall_pass else "fail",
        "p95_sla_ms": sla_val,
        "sla_passed": sla_passed,
        "iterations": iterations,
        "native_binary": str(native_path),
        "hooks_json_audit": hooks_audit,
        "events": events_out,
        "aggregate": aggregate,
        "diagnostics": diagnostics,
    }


__all__ = [
    "DAEMON_SUPPORTED_EVENTS",
    "DEFAULT_CRUCIBLE_ITERATIONS",
    "DEFAULT_DIRECT_BINARY_SLA_MS",
    "DEFAULT_MAX_P50_MS",
    "DEFAULT_MAX_P99_MS",
    "DEFAULT_SLA_MS",
    "EVENT_TO_NATIVE_SUBCMD",
    "HOOK_CRUCIBLE_SCHEMA_VERSION",
    "HOOK_EVENTS",
    "REQUIRED_PARITY_PLATFORMS",
    "SCHEMA_VERSION",
    "audit_hooks_json_zero_python",
    "benchmark_hooks_json_subprocess",
    "build_arg_parser",
    "build_hook_event_payload",
    "compute_latency_stats",
    "discover_native_binary",
    "evaluate_cross_os_parity",
    "get_hook_bench_status",
    "main",
    "normalize_platform",
    "run_hook_latency_crucible",
    "run_zero_python_native_hook_audit",
    "validate_protojson_stdout",
]

HOOK_CRUCIBLE_SCHEMA_VERSION = "hook_crucible.v1"
DEFAULT_CRUCIBLE_ITERATIONS = 200
DEFAULT_MAX_P99_MS = 10.0
DEFAULT_MAX_P50_MS = 4.0


def _write_json_atomic(output_path: str | Path, payload: dict[str, Any]) -> Path:
    """Write JSON atomically via a temporary file in the same directory + ``os.replace``."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _extract_hooks_json_entries(hooks_data: Any) -> list[dict[str, Any]]:
    """Extract normalized hook command entries from a parsed ``hooks.json`` document.

    Supports:
    - ``{"hooks": {"<Event>": [{"hooks": [{"command": ...}]}]}}``
    - ``{"<Event>": [{"command": ...}]}``
    - ``{"<group>": {"enabled": true, "<Event>": [...]}}`` (disabled groups skipped)
    """
    entries_out: list[dict[str, Any]] = []
    if not isinstance(hooks_data, dict):
        return entries_out

    def _collect_event(event_name: str, items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if isinstance(item, str) and item.strip():
                entries_out.append({"event": event_name, "command": item.strip(), "is_list": False})
                continue
            if not isinstance(item, dict):
                continue
            nested = item.get("hooks")
            if isinstance(nested, list):
                for hook in nested:
                    if isinstance(hook, dict) and "command" in hook:
                        cmd = hook["command"]
                        if isinstance(cmd, list) and cmd:
                            entries_out.append({"event": event_name, "command": [str(x) for x in cmd], "is_list": True})
                        elif isinstance(cmd, str) and cmd.strip():
                            entries_out.append({"event": event_name, "command": cmd.strip(), "is_list": False})
            elif "command" in item:
                cmd = item["command"]
                if isinstance(cmd, list) and cmd:
                    entries_out.append({"event": event_name, "command": [str(x) for x in cmd], "is_list": True})
                elif isinstance(cmd, str) and cmd.strip():
                    entries_out.append({"event": event_name, "command": cmd.strip(), "is_list": False})

    if isinstance(hooks_data.get("hooks"), dict):
        for event_name, items in hooks_data["hooks"].items():
            _collect_event(str(event_name), items)
        return entries_out

    for key, value in hooks_data.items():
        if isinstance(value, list):
            _collect_event(str(key), value)
        elif isinstance(value, dict):
            if value.get("enabled") is False:
                continue
            for sub_key, sub_val in value.items():
                if sub_key == "enabled":
                    continue
                if isinstance(sub_val, list):
                    _collect_event(str(sub_key), sub_val)
    return entries_out


_POSIX_SHELL_BUILTINS: frozenset[str] = frozenset({"command", "if", "{"})
_SHELL_GUARD_OP_RE = re.compile(r"(?:&&|\|\||;|>)")
_COMMAND_V_RE = re.compile(r"\bcommand\s+-v\s+([^\s;&|>]+)")
_EXEC_BIN_RE = re.compile(r"\bexec\s+([^\s;&|>]+)")


def _find_posix_shell_windows() -> str | None:
    """Locate a native POSIX shell on Windows (Git Bash / MSYS), skipping WSL System32 bash."""
    for name in ("sh", "bash"):
        hit = shutil.which(name)
        if hit and "system32" not in hit.lower():
            return hit
    for candidate in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "sh.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "sh.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _is_shell_guarded_command(command: str) -> bool:
    """Return True when ``command`` uses POSIX shell builtins or control operators."""
    stripped = command.lstrip()
    if not stripped:
        return False
    first_token = stripped.split(None, 1)[0]
    if first_token in _POSIX_SHELL_BUILTINS:
        return True
    return _SHELL_GUARD_OP_RE.search(stripped) is not None


def _resolve_command_executable(command: str | list[str]) -> tuple[str | None, bool]:
    """Return ``(executable_token, exists)`` for a hook command."""
    if isinstance(command, list):
        if not command:
            return None, False
        exe = str(command[0]).strip()
    elif _is_shell_guarded_command(command):
        primary = command.split("||", 1)[0].strip()
        match = _COMMAND_V_RE.search(primary) or _EXEC_BIN_RE.search(primary)
        if match is not None:
            exe = match.group(1).strip().strip('"').strip("'")
        else:
            try:
                tokens = shlex.split(primary, posix=(os.name != "nt"))
            except ValueError:
                tokens = primary.split()
            if not tokens:
                return None, False
            exe = tokens[0].strip().strip('"').strip("'")
    else:
        primary = command.split("||", 1)[0].strip()
        try:
            tokens = shlex.split(primary, posix=(os.name != "nt"))
        except ValueError:
            tokens = primary.split()
        if not tokens:
            return None, False
        exe = tokens[0].strip().strip('"').strip("'")

    if not exe:
        return None, False
    candidate = Path(exe)
    if candidate.is_file():
        return exe, True
    if any(sep in exe for sep in ("/", "\\")) or candidate.is_absolute():
        return exe, False
    return exe, shutil.which(exe) is not None


def benchmark_hooks_json_subprocess(
    hooks_json_path: str | Path,
    *,
    iterations: int = DEFAULT_CRUCIBLE_ITERATIONS,
    max_p99_ms: float = DEFAULT_MAX_P99_MS,
    max_p50_ms: float = DEFAULT_MAX_P50_MS,
    timeout_s: float = 10.0,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Benchmark exact ``hooks.json`` commands via real wall-clock ``subprocess.run``.

    Fails closed (``status="failed_missing_binary"``) when any hook references a
    missing binary path instead of silently skipping it.
    """
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError(f"iterations must be a positive integer, got {iterations!r}")
    if isinstance(max_p99_ms, bool) or not isinstance(max_p99_ms, (int, float)) or float(max_p99_ms) <= 0:
        raise ValueError(f"max_p99_ms must be a positive number, got {max_p99_ms!r}")
    if isinstance(max_p50_ms, bool) or not isinstance(max_p50_ms, (int, float)) or float(max_p50_ms) <= 0:
        raise ValueError(f"max_p50_ms must be a positive number, got {max_p50_ms!r}")

    path = Path(hooks_json_path)
    p99_budget = float(max_p99_ms)
    p50_budget = float(max_p50_ms)
    base_cwd = str(Path(cwd).resolve()) if cwd is not None else str(path.resolve().parent)

    if not path.is_file():
        return {
            "schema_version": HOOK_CRUCIBLE_SCHEMA_VERSION,
            "timestamp_utc": _utc_now_iso(),
            "platform": normalize_platform(),
            "hooks_json": str(path),
            "iterations": iterations,
            "max_p99_ms": p99_budget,
            "max_p50_ms": p50_budget,
            "status": "failed_missing_binary",
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "cold_ms": None,
            "warm_ms": None,
            "missing_binaries": [{"event": "hooks.json", "executable": str(path), "reason": "file_not_found"}],
            "hooks": [],
            "diagnostics": [f"hooks.json not found: {path}"],
        }

    data = json.loads(path.read_text(encoding="utf-8"))
    entries = _extract_hooks_json_entries(data)
    missing_binaries: list[dict[str, Any]] = []
    hook_results: list[dict[str, Any]] = []
    all_samples: list[float] = []
    cold_samples: list[float] = []
    warm_samples: list[float] = []
    diagnostics: list[str] = []
    budget_ok = True

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

    for entry in entries:
        event_name = entry["event"]
        command = entry["command"]
        is_list = bool(entry["is_list"])
        exe_token, exe_exists = _resolve_command_executable(command)
        if not exe_exists:
            missing_binaries.append({
                "event": event_name,
                "executable": exe_token or "",
                "command": command,
                "reason": "binary_not_found",
            })
            hook_results.append({
                "event": event_name,
                "command": command,
                "status": "failed_missing_binary",
                "p50_ms": None,
                "p95_ms": None,
                "p99_ms": None,
                "cold_ms": None,
                "warm_ms": None,
                "errors": [f"missing binary: {exe_token}"],
            })
            continue

        payload_bytes = (
            json.dumps(
                build_hook_event_payload(
                    event_name if event_name in HOOK_EVENTS else "PreToolUse",
                    repo_root=base_cwd,
                ),
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")

        run_cmd: str | list[str] = command
        run_shell = not is_list
        if not is_list and os.name == "nt" and isinstance(command, str) and _is_shell_guarded_command(command):
            posix_shell = _find_posix_shell_windows()
            if posix_shell:
                run_cmd = [posix_shell, "-c", command]
                run_shell = False

        samples: list[float] = []
        errors: list[str] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            try:
                proc = subprocess.run(
                    run_cmd,
                    shell=run_shell,
                    input=payload_bytes,
                    capture_output=True,
                    check=False,
                    timeout=timeout_s,
                    cwd=base_cwd,
                    creationflags=creationflags,
                )
            except FileNotFoundError as exc:
                missing_binaries.append({
                    "event": event_name,
                    "executable": exe_token or str(exc.filename or ""),
                    "command": command,
                    "reason": f"FileNotFoundError: {exc}",
                })
                errors.append(f"FileNotFoundError: {exc}")
                break
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            samples.append(elapsed_ms)
            if proc.returncode != 0:
                stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                errors.append(f"exit_{proc.returncode}: {stderr_text or 'non-zero exit'}")

        if not samples:
            budget_ok = False
            hook_results.append({
                "event": event_name,
                "command": command,
                "status": "fail",
                "p50_ms": None,
                "p95_ms": None,
                "p99_ms": None,
                "cold_ms": None,
                "warm_ms": None,
                "errors": errors[:5],
            })
            continue

        stats = compute_latency_stats(samples)
        cold_ms = round(samples[0], 4)
        warm_slice = samples[1:] if len(samples) > 1 else samples
        warm_ms = round(sum(warm_slice) / len(warm_slice), 4)
        p50_val = stats["p50_ms"]
        p95_val = stats["p95_ms"]
        p99_val = stats["p99_ms"]

        hook_ok = (
            p99_val is not None
            and p50_val is not None
            and p99_val <= p99_budget
            and p50_val <= p50_budget
            and not errors
        )
        if not hook_ok:
            budget_ok = False
            if p99_val is not None and p99_val > p99_budget:
                diagnostics.append(f"{event_name} p99_ms={p99_val} exceeded max_p99_ms={p99_budget}")
            if p50_val is not None and p50_val > p50_budget:
                diagnostics.append(f"{event_name} p50_ms={p50_val} exceeded max_p50_ms={p50_budget}")

        all_samples.extend(samples)
        cold_samples.append(cold_ms)
        warm_samples.extend(warm_slice)
        hook_results.append({
            "event": event_name,
            "command": command,
            "status": "pass" if hook_ok else "fail",
            "samples": len(samples),
            "p50_ms": p50_val,
            "p95_ms": p95_val,
            "p99_ms": p99_val,
            "cold_ms": cold_ms,
            "warm_ms": warm_ms,
            "errors": errors[:5],
        })

    if missing_binaries:
        status = "failed_missing_binary"
        diagnostics.append(f"Detected {len(missing_binaries)} missing hook binary path(s)")
    elif not entries:
        status = "pass"
        diagnostics.append("No enabled hook entries found in hooks.json")
    elif budget_ok:
        status = "pass"
    else:
        status = "fail"

    agg = compute_latency_stats(all_samples)
    overall_cold = round(max(cold_samples), 4) if cold_samples else None
    overall_warm = round(sum(warm_samples) / len(warm_samples), 4) if warm_samples else None

    return {
        "schema_version": HOOK_CRUCIBLE_SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "platform": normalize_platform(),
        "hooks_json": str(path),
        "iterations": iterations,
        "max_p99_ms": p99_budget,
        "max_p50_ms": p50_budget,
        "status": status,
        "p50_ms": agg["p50_ms"],
        "p95_ms": agg["p95_ms"],
        "p99_ms": agg["p99_ms"],
        "cold_ms": overall_cold,
        "warm_ms": overall_warm,
        "missing_binaries": missing_binaries,
        "hooks": hook_results,
        "diagnostics": diagnostics,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for ``python -m fractalpus.hooks_bench.native_hook_crucible``."""
    parser = argparse.ArgumentParser(
        prog="native_hook_crucible",
        description="Real subprocess hook latency crucible and regression gate.",
    )
    parser.add_argument(
        "--hooks-json",
        dest="hooks_json",
        default="hooks.json",
        help="Path to hooks.json to benchmark (default: hooks.json).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_CRUCIBLE_ITERATIONS,
        help=f"Subprocess benchmark iterations per hook (default: {DEFAULT_CRUCIBLE_ITERATIONS}).",
    )
    parser.add_argument(
        "--max-p99-ms",
        dest="max_p99_ms",
        type=float,
        default=DEFAULT_MAX_P99_MS,
        help=f"Maximum allowed p99 latency in milliseconds (default: {DEFAULT_MAX_P99_MS}).",
    )
    parser.add_argument(
        "--max-p50-ms",
        dest="max_p50_ms",
        type=float,
        default=DEFAULT_MAX_P50_MS,
        help=f"Maximum allowed p50 latency in milliseconds (default: {DEFAULT_MAX_P50_MS}).",
    )
    parser.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the atomic JSON receipt.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the real subprocess hook latency crucible."""
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    receipt = benchmark_hooks_json_subprocess(
        args.hooks_json,
        iterations=args.iterations,
        max_p99_ms=args.max_p99_ms,
        max_p50_ms=args.max_p50_ms,
    )
    if args.output:
        _write_json_atomic(args.output, receipt)
    print(json.dumps(receipt, indent=2))
    return 0 if receipt.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
