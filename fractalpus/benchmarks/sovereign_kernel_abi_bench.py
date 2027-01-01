"""Read-only Sovereign Kernel ABI marshaling micro-benchmark harness.

Compares three marshaling paths in nanoseconds per operation using pure Python
standard library primitives:
  - ``flat_struct``: ``struct.Struct`` pack + unpack of a fixed C-style frame.
  - ``ctypes_struct``: ``ctypes.Structure`` field write + ``addressof`` /
    ``string_at`` round-trip.
  - ``json_ipc``: ``json.dumps().encode("utf-8")`` + ``json.loads()`` round-trip.

Optionally probes a compiled shared library (``.so``/``.dll``/``.dylib``).
When absent, nonexistent, unloadable, or missing the probe symbol, this module
honestly reports ``abi_mode="python_reference"`` and never fabricates native
calls.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import struct
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text

SCHEMA_VERSION = "1.0"
DEFAULT_ITERATIONS = 5000
DEFAULT_SAMPLES = 15
PROBE_SYMBOL_NAME = "sovereign_kernel_abi_ping"

# Fixed SovereignKernelABI-like frame:
#   slice_ptr (uint64), slice_len (uint64), out_result (int64),
#   err_code (int32), status_flags (uint32)
_FLAT_STRUCT = struct.Struct("<QQqiI")


class SovereignKernelFrame(ctypes.Structure):
    """C-ABI struct layout matching ``_FLAT_STRUCT``."""

    _fields_ = [
        ("slice_ptr", ctypes.c_uint64),
        ("slice_len", ctypes.c_uint64),
        ("out_result", ctypes.c_int64),
        ("err_code", ctypes.c_int32),
        ("status_flags", ctypes.c_uint32),
    ]


@dataclass(frozen=True)
class BenchmarkSampleResult:
    """Summary latency statistics for a single marshaling path."""

    name: str
    iterations: int
    samples: int
    total_ns: int
    ns_per_op: float
    p50_ns: float
    p95_ns: float
    p99_ns: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "iterations": self.iterations,
            "samples": self.samples,
            "total_ns": self.total_ns,
            "ns_per_op": round(self.ns_per_op, 3),
            "p50_ns": round(self.p50_ns, 3),
            "p95_ns": round(self.p95_ns, 3),
            "p99_ns": round(self.p99_ns, 3),
        }


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def _run_bench(
    name: str,
    iterations: int,
    samples: int,
    fn: Any,
) -> BenchmarkSampleResult:
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    if samples < 1:
        raise ValueError("samples must be >= 1")

    per_op_samples: list[float] = []
    total_ns = 0
    for sample_idx in range(samples):
        start_ns = time.perf_counter_ns()
        fn(iterations, sample_idx)
        elapsed_ns = time.perf_counter_ns() - start_ns
        elapsed_ns = max(elapsed_ns, 0)
        total_ns += elapsed_ns
        per_op_samples.append(elapsed_ns / float(iterations))

    sorted_samples = sorted(per_op_samples)
    total_ops = iterations * samples
    ns_per_op = total_ns / float(total_ops)
    return BenchmarkSampleResult(
        name=name,
        iterations=iterations,
        samples=samples,
        total_ns=total_ns,
        ns_per_op=ns_per_op,
        p50_ns=_percentile(sorted_samples, 0.50),
        p95_ns=_percentile(sorted_samples, 0.95),
        p99_ns=_percentile(sorted_samples, 0.99),
    )


def _bench_flat_struct(iterations: int, sample_idx: int) -> int:
    pack = _FLAT_STRUCT.pack
    unpack = _FLAT_STRUCT.unpack
    ptr = 0x10000000 + sample_idx
    length = 4096
    err_code = 0
    status_flags = 1
    acc = 0
    for i in range(iterations):
        buf = pack(ptr, length, i, err_code, status_flags)
        _, _, out_val, _, _ = unpack(buf)
        acc ^= out_val
    return acc


def _bench_ctypes_struct(iterations: int, sample_idx: int) -> int:
    frame = SovereignKernelFrame()
    addr = ctypes.addressof(frame)
    size = ctypes.sizeof(frame)
    string_at = ctypes.string_at
    ptr = 0x10000000 + sample_idx
    length = 4096
    err_code = 0
    status_flags = 1
    acc = 0
    for i in range(iterations):
        frame.slice_ptr = ptr
        frame.slice_len = length
        frame.out_result = i
        frame.err_code = err_code
        frame.status_flags = status_flags
        raw = string_at(addr, size)
        acc ^= raw[0] + len(raw)
    return acc


def _bench_json_ipc(iterations: int, sample_idx: int) -> int:
    dumps = json.dumps
    loads = json.loads
    ptr = 0x10000000 + sample_idx
    length = 4096
    err_code = 0
    status_flags = 1
    acc = 0
    for i in range(iterations):
        payload = {
            "slice_ptr": ptr,
            "slice_len": length,
            "out_result": i,
            "err_code": err_code,
            "status_flags": status_flags,
        }
        encoded = dumps(payload, separators=(",", ":")).encode("utf-8")
        decoded = loads(encoded)
        acc ^= decoded["out_result"]
    return acc


def probe_native_library(lib_path: str | Path | None) -> tuple[str, str]:
    """Probe an optional shared library for ``PROBE_SYMBOL_NAME``.

    Returns ``(abi_mode, lib_probe_status)``.
    """
    if lib_path is None:
        return "python_reference", "not_provided"
    raw = str(lib_path).strip()
    if not raw:
        return "python_reference", "not_provided"
    target = Path(raw)
    if not target.is_file():
        return "python_reference", "not_found"
    try:
        lib = ctypes.CDLL(str(target))
    except OSError:
        return "python_reference", "load_error"
    symbol = getattr(lib, PROBE_SYMBOL_NAME, None)
    if symbol is None or not callable(symbol):
        return "python_reference", "symbol_missing"
    try:
        symbol.restype = ctypes.c_int32
        _ = symbol()
    except OSError:
        return "python_reference", "load_error"
    return "native_cdll", "loaded"


def _get_commit_sha() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = result.stdout.strip()
    if result.returncode != 0 or not sha:
        return "unknown"
    return sha


def compute_receipt_sha256(receipt: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest over ``receipt`` without ``sha256``."""
    canonical_payload = {k: v for k, v in receipt.items() if k != "sha256"}
    canonical_bytes = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def run_benchmark(
    *,
    iterations: int = DEFAULT_ITERATIONS,
    samples: int = DEFAULT_SAMPLES,
    lib_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the Sovereign Kernel ABI marshaling micro-benchmarks."""
    abi_mode, lib_probe_status = probe_native_library(lib_path)

    flat = _run_bench("flat_struct", iterations, samples, _bench_flat_struct)
    ct = _run_bench("ctypes_struct", iterations, samples, _bench_ctypes_struct)
    jipc = _run_bench("json_ipc", iterations, samples, _bench_json_ipc)

    def _safe_ratio(num: float, den: float) -> float:
        return round(num / den, 3) if den > 0.0 else 0.0

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "os": platform.system(),
        "platform": platform.platform(),
        "cpu": platform.processor() or str(os.cpu_count() or "unknown"),
        "cpu_count": os.cpu_count() or 0,
        "python_version": platform.python_version(),
        "commit_sha": _get_commit_sha(),
        "abi_mode": abi_mode,
        "lib_probe_status": lib_probe_status,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "benchmarks": {
            "flat_struct": flat.to_dict(),
            "ctypes_struct": ct.to_dict(),
            "json_ipc": jipc.to_dict(),
        },
        "speedups": {
            "json_ipc_vs_flat_struct": _safe_ratio(jipc.ns_per_op, flat.ns_per_op),
            "json_ipc_vs_ctypes_struct": _safe_ratio(jipc.ns_per_op, ct.ns_per_op),
            "ctypes_struct_vs_flat_struct": _safe_ratio(ct.ns_per_op, flat.ns_per_op),
        },
    }
    receipt["sha256"] = compute_receipt_sha256(receipt)
    return receipt


def render_markdown_receipt(receipt: dict[str, Any]) -> str:
    """Render a human-readable Markdown summary of a benchmark receipt."""
    benches = receipt["benchmarks"]
    speedups = receipt["speedups"]
    lines = [
        "# Sovereign Kernel ABI Benchmark Receipt",
        "",
        f"- **Schema Version:** `{receipt['schema_version']}`",
        f"- **ABI Mode:** `{receipt['abi_mode']}` (`lib_probe_status={receipt['lib_probe_status']}`)",
        f"- **OS / Platform:** `{receipt['os']}` / `{receipt['platform']}`",
        f"- **CPU:** `{receipt['cpu']}` (`cpu_count={receipt['cpu_count']}`)",
        f"- **Python:** `{receipt['python_version']}`",
        f"- **Commit:** `{receipt['commit_sha']}`",
        f"- **Timestamp (UTC):** `{receipt['timestamp_utc']}`",
        f"- **SHA-256:** `{receipt['sha256']}`",
        "",
        "## Marshaling Latency (`ns_per_op`)",
        "",
        "| Path | Iterations | Samples | `ns_per_op` | `p50_ns` | `p95_ns` | `p99_ns` | `total_ns` |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in ("flat_struct", "ctypes_struct", "json_ipc"):
        row = benches[name]
        lines.append(
            f"| `{name}` | {row['iterations']} | {row['samples']} "
            f"| {row['ns_per_op']:.3f} | {row['p50_ns']:.3f} | {row['p95_ns']:.3f} "
            f"| {row['p99_ns']:.3f} | {row['total_ns']} |"
        )
    lines.extend(
        [
            "",
            "## Speedup Ratios",
            "",
            f"- `json_ipc_vs_flat_struct`: **{speedups['json_ipc_vs_flat_struct']:.3f}x**",
            f"- `json_ipc_vs_ctypes_struct`: **{speedups['json_ipc_vs_ctypes_struct']:.3f}x**",
            f"- `ctypes_struct_vs_flat_struct`: **{speedups['ctypes_struct_vs_flat_struct']:.3f}x**",
            "",
        ]
    )
    return "\n".join(lines)


def write_receipt(
    receipt: dict[str, Any],
    *,
    json_path: str | Path | None = None,
    markdown_path: str | Path | None = None,
) -> None:
    """Atomically persist receipt JSON and/or Markdown files."""
    if json_path is not None:
        atomic_write_json(json_path, receipt)
    if markdown_path is not None:
        atomic_write_text(markdown_path, render_markdown_receipt(receipt))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Sovereign Kernel ABI marshaling micro-benchmark.",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_ITERATIONS,
        help="Iterations per sample (default: %(default)s).",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=DEFAULT_SAMPLES,
        help="Number of timed samples per path (default: %(default)s).",
    )
    parser.add_argument(
        "--lib",
        dest="lib_path",
        default=None,
        help="Optional path to a compiled shared library (.so/.dll/.dylib).",
    )
    parser.add_argument(
        "--out-json",
        dest="out_json",
        default=None,
        help="Optional output path for JSON receipt.",
    )
    parser.add_argument(
        "--out-md",
        dest="out_md",
        default=None,
        help="Optional output path for Markdown receipt.",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="Print receipt JSON to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    receipt = run_benchmark(
        iterations=args.iterations,
        samples=args.samples,
        lib_path=args.lib_path,
    )
    write_receipt(
        receipt,
        json_path=args.out_json,
        markdown_path=args.out_md,
    )
    if args.print_json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
