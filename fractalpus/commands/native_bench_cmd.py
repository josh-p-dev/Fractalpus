"""CLI command for live head-to-head native-vs-Python runtime benchmarks.

Discovers available native commands dynamically via ``<native_bin> capabilities --json``
(zero frozen command list) and benchmarks safe read-only/self-test commands over
``N`` samples using ``time.perf_counter()``.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command
from fractalpus.native_cutover.blood_path import locate_fractalpus_native

_HELP = "Benchmark dynamically discovered native binary commands against Python baselines"
_DEFAULT_SAMPLES = 5
_SUBPROCESS_TIMEOUT_S = 30.0

# Read-only / self-test argv suffixes for safe benchmarking execution.
_SAFE_NATIVE_ARGS: dict[str, tuple[str, ...]] = {
    "--version": ("--version",),
    "version": ("version",),
    "health": ("health", "--json"),
    "capabilities": ("capabilities", "--json"),
    "self-test": ("self-test",),
    "help": ("help",),
    "status": ("status", "--json"),
    "doctor": ("doctor", "--json"),
}

# Python CLI baselines paired with matching safe read-only commands.
_PYTHON_BASELINE_ARGS: dict[str, tuple[str, ...]] = {
    "--version": (sys.executable, "-m", "fractalpus.cli", "--version"),
    "version": (sys.executable, "-m", "fractalpus.cli", "--version"),
    "status": (sys.executable, "-m", "fractalpus.cli", "status", "--json"),
    "doctor": (sys.executable, "-m", "fractalpus.cli", "doctor", "--json"),
    "help": (sys.executable, "-m", "fractalpus.cli", "--help"),
}


def compute_percentiles(samples_ms: Sequence[float]) -> tuple[float | None, float | None]:
    """Return ``(median_ms, p95_ms)`` for non-empty millisecond samples."""
    if not samples_ms:
        return None, None
    ordered = sorted(float(v) for v in samples_ms)
    median_ms = float(statistics.median(ordered))
    rank = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    p95_ms = ordered[rank]
    return round(median_ms, 4), round(p95_ms, 4)


def compute_speedup_ratio(
    python_median_ms: float | None,
    native_median_ms: float | None,
) -> float | None:
    """Return ``python_median_ms / native_median_ms`` when both are positive."""
    if (
        python_median_ms is None
        or native_median_ms is None
        or python_median_ms <= 0.0
        or native_median_ms <= 0.0
    ):
        return None
    return round(python_median_ms / native_median_ms, 4)


def _run_timed_subprocess(
    cmd: Sequence[str],
    *,
    timeout_s: float = _SUBPROCESS_TIMEOUT_S,
) -> tuple[float, int, str, str]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return elapsed_ms, proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return elapsed_ms, -1, "", f"timeout after {timeout_s}s"
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return elapsed_ms, -1, "", str(exc)


def discover_native_commands(
    binary_path: Path,
    *,
    runner: Callable[..., tuple[float, int, str, str]] | None = None,
) -> tuple[list[str] | None, str | None, dict[str, Any]]:
    """Query ``<binary_path> capabilities --json`` and return discovered commands."""
    exec_fn = runner or _run_timed_subprocess
    _elapsed, rc, stdout, stderr = exec_fn([str(binary_path), "capabilities", "--json"])
    if rc != 0:
        return None, "capabilities_failed", {
            "returncode": rc,
            "stderr": stderr.strip()[:400],
            "stdout": stdout.strip()[:400],
        }
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return None, "capabilities_invalid_json", {
            "error": str(exc),
            "stdout": stdout.strip()[:400],
        }
    if not isinstance(payload, dict):
        return None, "capabilities_invalid_schema", {
            "error": "capabilities output must be a JSON object",
        }
    raw_commands = payload.get("native_commands")
    if not isinstance(raw_commands, list):
        return None, "capabilities_invalid_schema", {
            "error": "capabilities output missing native_commands list",
        }
    seen: set[str] = set()
    discovered: list[str] = []
    for item in raw_commands:
        if isinstance(item, str):
            name = item.strip()
            if name and name not in seen:
                seen.add(name)
                discovered.append(name)
    meta = {
        "binary_name": payload.get("binary"),
        "version": payload.get("version"),
        "native_ok": bool(payload.get("ok", True)),
    }
    return discovered, None, meta


def _parse_command_filter(raw_commands: Sequence[str] | None) -> set[str] | None:
    if not raw_commands:
        return None
    selected: set[str] = set()
    for entry in raw_commands:
        for part in entry.split(","):
            token = part.strip()
            if token:
                selected.add(token)
    return selected or None


def run_native_bench(
    *,
    samples: int = _DEFAULT_SAMPLES,
    binary: Path | str | None = None,
    command_filter: Sequence[str] | None = None,
    locator: Callable[[], Path | None] | None = None,
    runner: Callable[..., tuple[float, int, str, str]] | None = None,
) -> dict[str, Any]:
    """Run live native-vs-Python benchmark across dynamically discovered commands."""
    if samples < 1:
        raise ValueError("samples must be >= 1")

    if binary is not None:
        candidate = Path(binary)
        binary_path: Path | None = candidate if candidate.is_file() else None
    else:
        find_fn = locator or locate_fractalpus_native
        binary_path = find_fn()

    if binary_path is None:
        return {
            "ok": False,
            "reason": "binary_missing",
            "binary": None,
            "samples": samples,
            "discovered_commands": [],
            "results": [],
        }

    exec_fn = runner or _run_timed_subprocess
    discovered, err_reason, err_or_meta = discover_native_commands(
        binary_path,
        runner=exec_fn,
    )
    if discovered is None:
        return {
            "ok": False,
            "reason": err_reason or "capabilities_failed",
            "binary": str(binary_path),
            "samples": samples,
            "detail": err_or_meta,
            "discovered_commands": [],
            "results": [],
        }

    selected = _parse_command_filter(command_filter)
    target_commands = [cmd for cmd in discovered if selected is None or cmd in selected]

    results: list[dict[str, Any]] = []
    for cmd_name in target_commands:
        native_args = _SAFE_NATIVE_ARGS.get(cmd_name)
        if native_args is None:
            results.append(
                {
                    "command": cmd_name,
                    "status": "skipped_non_readonly",
                    "samples": 0,
                    "native_median_ms": None,
                    "native_p95_ms": None,
                    "native_returncode": None,
                    "baseline_available": False,
                    "python_median_ms": None,
                    "python_p95_ms": None,
                    "python_returncode": None,
                    "speedup_ratio": None,
                    "live_verified": False,
                }
            )
            continue

        native_times: list[float] = []
        native_rcs: list[int] = []
        for _ in range(samples):
            elapsed_ms, rc, _out, _err = exec_fn([str(binary_path), *native_args])
            native_times.append(elapsed_ms)
            native_rcs.append(rc)

        native_median, native_p95 = compute_percentiles(native_times)
        native_ok = all(rc == 0 for rc in native_rcs)
        last_native_rc = native_rcs[-1] if native_rcs else None

        py_args = _PYTHON_BASELINE_ARGS.get(cmd_name)
        if py_args is None:
            results.append(
                {
                    "command": cmd_name,
                    "status": "ok" if native_ok else "native_failed",
                    "samples": len(native_times),
                    "native_median_ms": native_median,
                    "native_p95_ms": native_p95,
                    "native_returncode": last_native_rc,
                    "baseline_available": False,
                    "python_median_ms": None,
                    "python_p95_ms": None,
                    "python_returncode": None,
                    "speedup_ratio": None,
                    "live_verified": False,
                }
            )
            continue

        py_times: list[float] = []
        py_rcs: list[int] = []
        for _ in range(samples):
            elapsed_ms, rc, _out, _err = exec_fn(list(py_args))
            py_times.append(elapsed_ms)
            py_rcs.append(rc)

        py_median, py_p95 = compute_percentiles(py_times)
        py_ok = all(rc == 0 for rc in py_rcs)
        last_py_rc = py_rcs[-1] if py_rcs else None
        speedup = (
            compute_speedup_ratio(py_median, native_median)
            if (native_ok and py_ok)
            else None
        )
        results.append(
            {
                "command": cmd_name,
                "status": "ok" if (native_ok and py_ok) else "partial_failure",
                "samples": len(native_times),
                "native_median_ms": native_median,
                "native_p95_ms": native_p95,
                "native_returncode": last_native_rc,
                "baseline_available": True,
                "python_median_ms": py_median,
                "python_p95_ms": py_p95,
                "python_returncode": last_py_rc,
                "speedup_ratio": speedup,
                "live_verified": bool(native_ok and py_ok and speedup is not None),
            }
        )

    return {
        "ok": True,
        "reason": "ok",
        "binary": str(binary_path),
        "binary_meta": err_or_meta,
        "samples": samples,
        "discovered_commands": discovered,
        "results": results,
    }


def _format_table(report: dict[str, Any]) -> str:
    if not report["ok"]:
        return f"native-bench: ok=false reason={report['reason']}"
    header = (
        f"native-bench: binary={report['binary']} samples={report['samples']} "
        f"discovered={len(report['discovered_commands'])}"
    )
    lines = [header]
    for row in report["results"]:
        cmd = row["command"]
        n_med = f"{row['native_median_ms']:.2f}ms" if row["native_median_ms"] is not None else "-"
        n_p95 = f"{row['native_p95_ms']:.2f}ms" if row["native_p95_ms"] is not None else "-"
        p_med = f"{row['python_median_ms']:.2f}ms" if row["python_median_ms"] is not None else "-"
        ratio = f"{row['speedup_ratio']:.2f}x" if row["speedup_ratio"] is not None else "n/a"
        lines.append(
            f"  {cmd:<18} status={row['status']:<20} "
            f"native_med={n_med:<10} native_p95={n_p95:<10} "
            f"py_med={p_med:<10} speedup={ratio} "
            f"live_verified={str(row['live_verified']).lower()}"
        )
    return "\n".join(lines)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("native-bench", help=_HELP, description=_HELP)
    parser.add_argument(
        "--samples",
        type=int,
        default=_DEFAULT_SAMPLES,
        help=f"Number of timed samples per command (default: {_DEFAULT_SAMPLES})",
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=None,
        help="Optional explicit path to fractalpus-native binary",
    )
    parser.add_argument(
        "--commands",
        nargs="+",
        default=None,
        help="Optional command filter (space- or comma-separated)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    parser.set_defaults(func=cmd_native_bench)
    return parser


@register_command(
    name="native-bench",
    help=_HELP,
    register_parser=register_parser,
    group="native",
)
def cmd_native_bench(args: argparse.Namespace) -> int:
    samples = int(getattr(args, "samples", _DEFAULT_SAMPLES))
    if samples < 1:
        payload = {
            "ok": False,
            "reason": "invalid_samples",
            "binary": None,
            "samples": samples,
            "discovered_commands": [],
            "results": [],
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(_format_table(payload))
        return 2

    report = run_native_bench(
        samples=samples,
        binary=getattr(args, "binary", None),
        command_filter=getattr(args, "commands", None),
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_table(report))
    return 0 if report["ok"] else 1
