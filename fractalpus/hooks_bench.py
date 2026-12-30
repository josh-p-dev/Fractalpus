"""Reproducible latency benchmark harness for Fractalpus hook dispatch paths.

Pure Python 3.10+ stdlib only, LF line endings.

Benchmarks two dispatch paths across N consecutive invocations (after 1 warmup):
  1. Native Pure-Blood S0 binary resolved via `hooks_s0_cutover.resolve_native_hooks_binary`.
  2. Warm IPC `hooks/hook_daemon.py` fallback path with native hooks disabled.

CLI:
  python -B -m fractalpus.hooks_bench [--iterations 100] [--event PreToolUse] [--json] [--repo-root PATH]
"""
from __future__ import annotations

import argparse
import contextlib
import importlib
import importlib.util
import json
import math
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.hooks_s0_cutover import (
    _WIN32_NO_WINDOW,
    build_native_command,
    normalize_hook_event,
    resolve_native_hooks_binary,
)

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _compute_percentiles(samples_ms: list[float]) -> dict[str, float]:
    """Compute exact p50/p95/p99/min/max/mean in milliseconds, rounded to 3 decimals."""
    if not samples_ms:
        return {
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "min_ms": 0.0,
            "max_ms": 0.0,
            "mean_ms": 0.0,
        }
    ordered = sorted(float(x) for x in samples_ms)
    n = len(ordered)

    def _pct(p: float) -> float:
        if n == 1:
            return ordered[0]
        rank = (p / 100.0) * (n - 1)
        lo = math.floor(rank)
        hi = math.ceil(rank)
        if lo == hi:
            return ordered[lo]
        frac = rank - lo
        return ordered[lo] + (ordered[hi] - ordered[lo]) * frac

    return {
        "p50_ms": round(_pct(50.0), 3),
        "p95_ms": round(_pct(95.0), 3),
        "p99_ms": round(_pct(99.0), 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(sum(ordered) / n, 3),
    }


def _sample_payload(event_type: str, repo_root: Path | None) -> dict[str, Any]:
    """Build a minimal deterministic hook payload for benchmarking."""
    cwd = str(repo_root) if repo_root is not None else str(Path.cwd())
    if event_type in ("PreToolUse", "PostToolUse"):
        return {
            "hook_event_name": event_type,
            "tool_name": "read_file",
            "tool_input": {"path": "README.md"},
            "cwd": cwd,
        }
    return {
        "hook_event_name": event_type,
        "prompt": "benchmark ping",
        "cwd": cwd,
    }


def _load_hook_daemon_module(repo_root: Path | None) -> Any:
    """Load `hooks.hook_daemon` from normal imports or by file path."""
    with contextlib.suppress(ImportError, ModuleNotFoundError):
        return importlib.import_module("hooks.hook_daemon")

    roots: list[Path] = []
    if repo_root is not None:
        roots.append(repo_root)
    if _PLUGIN_ROOT not in roots:
        roots.append(_PLUGIN_ROOT)

    for root in roots:
        mod_path = root / "hooks" / "hook_daemon.py"
        if not mod_path.is_file():
            continue
        cache_key = "hooks.hook_daemon"
        existing = sys.modules.get(cache_key)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(cache_key, str(mod_path))
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[cache_key] = module
        spec.loader.exec_module(module)
        return module
    raise ImportError("hooks/hook_daemon.py not found")


def _benchmark_native_s0(
    *,
    iterations: int,
    canonical_event: str,
    phase: str,
    payload: dict[str, Any],
    repo_root: Path | None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Benchmark the Pure-Blood S0 native binary path."""
    bin_path = resolve_native_hooks_binary(repo_root=repo_root, payload=payload)
    if bin_path is None:
        return {
            "native_available": False,
            "reason": "native_binary_not_found",
        }

    cmd = build_native_command(bin_path, phase)
    stdin_data = json.dumps(payload, separators=(",", ":"))

    def _invoke_once() -> bool:
        proc = subprocess.run(
            cmd,
            input=stdin_data,
            text=True,
            capture_output=True,
            shell=False,
            check=False,
            timeout=timeout_s,
            creationflags=_WIN32_NO_WINDOW,
        )
        return proc.returncode == 0

    # Warmup invocation.
    try:
        warmup_ok = _invoke_once()
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "native_available": False,
            "binary_path": str(bin_path),
            "reason": f"native_warmup_error:{type(exc).__name__}:{exc}",
        }
    if not warmup_ok:
        return {
            "native_available": False,
            "binary_path": str(bin_path),
            "reason": "native_warmup_nonzero_exit",
        }

    samples_ms: list[float] = []
    ok_count = 0
    error_count = 0
    for _ in range(iterations):
        t0 = time.perf_counter()
        try:
            ok = _invoke_once()
        except (OSError, subprocess.SubprocessError):
            ok = False
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        samples_ms.append(elapsed_ms)
        if ok:
            ok_count += 1
        else:
            error_count += 1

    stats = _compute_percentiles(samples_ms)
    return {
        "native_available": True,
        "binary_path": str(bin_path),
        "event_type": canonical_event,
        "command": cmd,
        **stats,
        "ok_count": ok_count,
        "error_count": error_count,
    }


def _shutdown_daemon_proc(
    daemon_mod: Any,
    proc: subprocess.Popen[Any] | None,
    state_path: Path,
) -> None:
    """Best-effort clean shutdown of a benchmark `hook_daemon.py` instance."""
    # Try module-provided shutdown helper first if present.
    for helper_name in ("stop_daemon", "shutdown_daemon"):
        helper = getattr(daemon_mod, helper_name, None)
        if callable(helper):
            try:
                helper(state_path=state_path)
            except TypeError:
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    helper(str(state_path))
            except (OSError, RuntimeError, ValueError):
                pass  # best-effort shutdown
            break

    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except (OSError, subprocess.SubprocessError):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
                proc.wait(timeout=2.0)


def _benchmark_ipc_daemon(
    *,
    iterations: int,
    phase: str,
    payload: dict[str, Any],
    repo_root: Path | None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Benchmark the warm IPC `hooks/hook_daemon.py` fallback path."""
    try:
        daemon_mod = _load_hook_daemon_module(repo_root)
    except (ImportError, OSError, SyntaxError) as exc:
        return {
            "daemon_available": False,
            "reason": f"daemon_import_error:{type(exc).__name__}:{exc}",
        }

    dispatch_fn = getattr(daemon_mod, "dispatch_via_daemon", None)
    if not callable(dispatch_fn):
        return {
            "daemon_available": False,
            "reason": "dispatch_via_daemon_missing",
        }

    prev_disable = os.environ.get("FRACTALPUS_DISABLE_NATIVE_HOOKS")
    os.environ["FRACTALPUS_DISABLE_NATIVE_HOOKS"] = "1"
    start_fn = getattr(daemon_mod, "start_daemon", None)
    try:
        with tempfile.TemporaryDirectory(prefix="fractalpus-hooks-bench-") as tmp_dir:
            state_path = Path(tmp_dir) / "hook_daemon_state.json"
            if callable(start_fn):
                try:
                    start_info = start_fn(repo_root=repo_root, state_path=state_path)
                    if not isinstance(start_info, dict) or not start_info.get("ok"):
                        return {
                            "daemon_available": False,
                            "reason": "daemon_start_failed",
                        }
                except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                    return {
                        "daemon_available": False,
                        "reason": f"daemon_start_error:{type(exc).__name__}:{exc}",
                    }

            def _call_daemon(*, call_timeout_s: float) -> dict[str, Any] | None:
                raw_res = dispatch_fn(
                    phase,
                    payload,
                    repo_root=repo_root,
                    state_path=state_path,
                    auto_start=False,
                    timeout_s=call_timeout_s,
                )
                if isinstance(raw_res, tuple) and raw_res:
                    return raw_res[0] if isinstance(raw_res[0], dict) else None
                return raw_res if isinstance(raw_res, dict) else None

            try:
                # Single warmup call with generous timeout to prime lazy guard cells.
                warmup_resp: dict[str, Any] | None = None
                try:
                    warmup_resp = _call_daemon(call_timeout_s=max(timeout_s, 10.0))
                except (OSError, RuntimeError, ValueError, TypeError) as exc:
                    return {
                        "daemon_available": False,
                        "reason": f"daemon_warmup_error:{type(exc).__name__}:{exc}",
                    }
                if not isinstance(warmup_resp, dict):
                    return {
                        "daemon_available": False,
                        "reason": "daemon_warmup_unavailable",
                    }

                samples_ms: list[float] = []
                ok_count = 0
                error_count = 0
                for _ in range(iterations):
                    t0 = time.perf_counter()
                    try:
                        resp = _call_daemon(call_timeout_s=max(timeout_s, 5.0))
                        ok = isinstance(resp, dict)
                    except (OSError, RuntimeError, ValueError, TypeError):
                        ok = False
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    samples_ms.append(elapsed_ms)
                    if ok:
                        ok_count += 1
                    else:
                        error_count += 1

                stats = _compute_percentiles(samples_ms)
                return {
                    "daemon_available": True,
                    **stats,
                    "ok_count": ok_count,
                    "error_count": error_count,
                }
            finally:
                _shutdown_daemon_proc(daemon_mod, None, state_path)
    finally:
        if prev_disable is None:
            os.environ.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)
        else:
            os.environ["FRACTALPUS_DISABLE_NATIVE_HOOKS"] = prev_disable


def run_benchmark(
    iterations: int = 100,
    event_type: str = "PreToolUse",
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the hook latency benchmark and return the structured JSON-serializable report."""
    if iterations < 1:
        raise ValueError(f"iterations must be >= 1, got {iterations}")
    canonical_event, phase = normalize_hook_event(event_type)
    resolved_root = Path(repo_root).resolve() if repo_root is not None else None
    payload = _sample_payload(canonical_event, resolved_root)

    native_s0 = _benchmark_native_s0(
        iterations=iterations,
        canonical_event=canonical_event,
        phase=phase,
        payload=payload,
        repo_root=resolved_root,
    )
    ipc_daemon = _benchmark_ipc_daemon(
        iterations=iterations,
        phase=phase,
        payload=payload,
        repo_root=resolved_root,
    )

    return {
        "schema_version": "1.0",
        "event_type": canonical_event,
        "iterations": iterations,
        "platform": platform.platform(),
        "native_s0": native_s0,
        "ipc_daemon_fallback": ipc_daemon,
    }


def _format_human_table(report: dict[str, Any]) -> str:
    """Format a concise human-readable latency summary table."""
    lines = [
        f"Hook Dispatch Latency Benchmark (event={report['event_type']}, iterations={report['iterations']})",
        f"Platform: {report['platform']}",
        "",
        f"{'Path':<24} {'Status':<12} {'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8} {'ok/err':>10}",
        "-" * 74,
    ]
    rows: list[tuple[str, dict[str, Any], str]] = [
        ("native_s0", report["native_s0"], "native_available"),
        ("ipc_daemon_fallback", report["ipc_daemon_fallback"], "daemon_available"),
    ]
    for label, data, avail_key in rows:
        if data.get(avail_key):
            ok_err = f"{data.get('ok_count', 0)}/{data.get('error_count', 0)}"
            lines.append(
                f"{label:<24} {'available':<12} "
                f"{data.get('p50_ms', 0.0):>8.3f} "
                f"{data.get('p95_ms', 0.0):>8.3f} "
                f"{data.get('p99_ms', 0.0):>8.3f} "
                f"{ok_err:>10}"
            )
        else:
            reason = str(data.get("reason", "unavailable"))
            lines.append(f"{label:<24} {'unavailable':<12} {'-':>8} {'-':>8} {'-':>8}   ({reason})")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m fractalpus.hooks_bench",
        description="Benchmark Fractalpus hook dispatch latency (Native S0 vs warm IPC daemon).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=100,
        help="Number of measured invocations per backend after 1 warmup (default: 100).",
    )
    parser.add_argument(
        "--event",
        dest="event_type",
        default="PreToolUse",
        help="Hook event type to benchmark (default: PreToolUse).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit only valid JSON to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root used for binary/daemon discovery.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = run_benchmark(
        iterations=args.iterations,
        event_type=args.event_type,
        repo_root=args.repo_root,
    )
    if args.as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(_format_human_table(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
