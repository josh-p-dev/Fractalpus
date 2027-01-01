"""Native hook latency receipt generator and FOOM Markdown updater (#8346).

Pure Python 3.10+ standard library plus ``fractalpus.fs_atomic`` for atomic writes.
Measures real subprocess latencies with ``time.perf_counter()``, records host and
binary metadata (SHA-256, git commit SHA), enforces an honest ``PASS`` / ``REGRESSION``
verdict against ``target_ms``, and writes deterministic JSON and Markdown receipts.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import platform
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text

MARKER_START = "<!-- CO1_NATIVE_HOOK_LATENCY_START -->"
MARKER_END = "<!-- CO1_NATIVE_HOOK_LATENCY_END -->"
VALID_HONESTY_TIERS: tuple[str, ...] = ("live_verified", "unit_verified")
VALID_KINDS: tuple[str, ...] = ("native", "baseline")


def _round_ms(value: float) -> float:
    return round(float(value), 4)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return _round_ms(sorted_values[0])
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return _round_ms(sorted_values[low])
    weight = rank - low
    return _round_ms(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight)


def compute_percentiles(samples: list[float]) -> dict[str, float]:
    """Compute ``min_ms``, ``p50_ms``, ``p95_ms``, ``p99_ms``, and ``max_ms``."""
    ordered = sorted(float(x) for x in samples)
    if not ordered:
        return {
            "min_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
        }
    return {
        "min_ms": _round_ms(ordered[0]),
        "p50_ms": _percentile(ordered, 50.0),
        "p95_ms": _percentile(ordered, 95.0),
        "p99_ms": _percentile(ordered, 99.0),
        "max_ms": _round_ms(ordered[-1]),
    }


def sha256_file(path: Path | str) -> str | None:
    """Return lowercase hex SHA-256 of ``path``, or ``None`` if unavailable."""
    target = Path(path)
    if not target.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _resolve_binary_path(command: list[str], explicit_path: str | None) -> str | None:
    if explicit_path:
        return str(Path(explicit_path))
    if not command:
        return None
    head = command[0]
    candidate = Path(head)
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(head)
    return found


def get_git_commit_sha(repo_root: Path | None = None) -> str:
    """Return current git HEAD SHA or ``'unknown'`` if unavailable."""
    cwd = str(repo_root) if repo_root is not None else None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = proc.stdout.strip()
    if proc.returncode == 0 and sha:
        return sha
    return "unknown"


def collect_host_metadata(repo_root: Path | None = None) -> dict[str, str]:
    """Collect OS, platform, CPU, Python version, git commit SHA, and UTC timestamp."""
    cpu = platform.processor() or platform.machine() or "unknown"
    return {
        "os": sys.platform,
        "platform": platform.platform(),
        "cpu": cpu,
        "python_version": platform.python_version(),
        "commit_sha": get_git_commit_sha(repo_root),
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def measure_command_latency(
    name: str,
    command: list[str],
    *,
    kind: str = "native",
    cold_iterations: int = 1,
    warm_iterations: int = 5,
    stdin_data: bytes | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    binary_path: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Measure cold and warm subprocess latencies for ``command``."""
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
    if cold_iterations < 0 or warm_iterations < 0:
        raise ValueError("iteration counts must be non-negative")
    if not command:
        raise ValueError("command must be a non-empty list")

    resolved_bin = _resolve_binary_path(command, binary_path)
    binary_sha256 = sha256_file(resolved_bin) if resolved_bin else None

    cold_samples: list[float] = []
    warm_samples: list[float] = []
    error_count = 0
    returncode_last: int | None = None

    run_env = None
    if env is not None:
        run_env = os.environ.copy()
        run_env.update(env)

    cwd_str = str(cwd) if cwd is not None else None

    def _run_once() -> tuple[float, int | None, bool]:
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                command,
                input=stdin_data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=cwd_str,
                env=run_env,
                check=False,
                timeout=timeout_s,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return elapsed_ms, proc.returncode, proc.returncode != 0
        except (OSError, subprocess.SubprocessError):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return elapsed_ms, None, True

    for _ in range(cold_iterations):
        elapsed_ms, rc, failed = _run_once()
        cold_samples.append(elapsed_ms)
        returncode_last = rc
        if failed:
            error_count += 1

    for _ in range(warm_iterations):
        elapsed_ms, rc, failed = _run_once()
        warm_samples.append(elapsed_ms)
        returncode_last = rc
        if failed:
            error_count += 1

    return {
        "name": name,
        "kind": kind,
        "command": list(command),
        "binary_path": resolved_bin,
        "binary_sha256": binary_sha256,
        "cold_iterations": cold_iterations,
        "warm_iterations": warm_iterations,
        "cold": compute_percentiles(cold_samples),
        "warm": compute_percentiles(warm_samples),
        "returncode_last": returncode_last,
        "error_count": error_count,
    }


def run_native_hook_latency_report(
    specs: list[dict[str, Any]],
    *,
    target_ms: float = 5.0,
    honesty_tier: str = "live_verified",
    cold_iterations: int = 1,
    warm_iterations: int = 5,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run latency benchmarks for ``specs`` and return a JSON-serializable report."""
    if honesty_tier not in VALID_HONESTY_TIERS:
        raise ValueError(
            f"honesty_tier must be one of {VALID_HONESTY_TIERS}, got {honesty_tier!r}"
        )

    results: list[dict[str, Any]] = []
    for spec in specs:
        res = measure_command_latency(
            name=str(spec["name"]),
            command=list(spec["command"]),
            kind=str(spec.get("kind", "native")),
            cold_iterations=int(spec.get("cold_iterations", cold_iterations)),
            warm_iterations=int(spec.get("warm_iterations", warm_iterations)),
            stdin_data=spec.get("stdin_data"),
            cwd=spec.get("cwd"),
            env=spec.get("env"),
            binary_path=spec.get("binary_path"),
            timeout_s=float(spec.get("timeout_s", 30.0)),
        )
        results.append(res)

    native_results = [r for r in results if r["kind"] == "native"]
    if (
        native_results
        and all(r["error_count"] == 0 for r in native_results)
        and all(r["warm"]["p99_ms"] <= target_ms for r in native_results)
    ):
        status = "PASS"
    else:
        status = "REGRESSION"

    return {
        "schema_version": "1.0",
        "honesty_tier": honesty_tier,
        "status": status,
        "target_ms": float(target_ms),
        "host": collect_host_metadata(repo_root),
        "results": results,
        "generated_by": "fractalpus.benchmarks.native_hook_latency_report",
    }


def _short_sha(value: str | None) -> str:
    if not value:
        return "n/a"
    if len(value) > 16:
        return f"`{value[:16]}…`"
    return f"`{value}`"


def render_foom_receipt_markdown(
    report: dict[str, Any],
    *,
    cli_command: str | None = None,
) -> str:
    """Render deterministic Markdown receipt wrapped in idempotent markers."""
    host = report.get("host", {})
    cmd_text = cli_command or (
        "python -m fractalpus.benchmarks.native_hook_latency_report "
        f"--honesty-tier {report.get('honesty_tier', 'unit_verified')} "
        f"--target-ms {report.get('target_ms', 5.0)}"
    )
    lines = [
        MARKER_START,
        "## Native Hook Latency Report (#8346)",
        "",
        f"- **Honesty Tier:** `{report.get('honesty_tier', 'unknown')}`",
        f"- **Status:** **`{report.get('status', 'REGRESSION')}`** (target warm p99 `<= {report.get('target_ms', 5.0)} ms`)",
        f"- **Host:** `{host.get('os', 'unknown')}` / `{host.get('cpu', 'unknown')}` / Python `{host.get('python_version', 'unknown')}`",
        f"- **Commit SHA:** `{host.get('commit_sha', 'unknown')}`",
        f"- **Timestamp (UTC):** `{host.get('timestamp_utc', 'unknown')}`",
        "",
        "| Name | Kind | n (cold/warm) | Cold p50 (ms) | Warm p50 (ms) | Warm p95 (ms) | Warm p99 (ms) | Binary SHA-256 |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for row in report.get("results", []):
        cold = row.get("cold", {})
        warm = row.get("warm", {})
        lines.append(
            f"| `{row.get('name', 'unknown')}` "
            f"| `{row.get('kind', 'native')}` "
            f"| {row.get('cold_iterations', 0)}/{row.get('warm_iterations', 0)} "
            f"| {cold.get('p50_ms', 0.0):.4f} "
            f"| {warm.get('p50_ms', 0.0):.4f} "
            f"| {warm.get('p95_ms', 0.0):.4f} "
            f"| {warm.get('p99_ms', 0.0):.4f} "
            f"| {_short_sha(row.get('binary_sha256'))} |"
        )
    lines.extend(
        [
            "",
            f"Regenerate: `{cmd_text}`",
            MARKER_END,
        ]
    )
    return "\n".join(lines) + "\n"


def update_foom_receipt_file(md_path: Path | str, section_md: str) -> None:
    """Idempotently replace or insert ``section_md`` in ``md_path`` atomically."""
    target = Path(md_path)
    normalized = section_md.strip() + "\n"
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""

    if MARKER_START in existing and MARKER_END in existing:
        start_idx = existing.index(MARKER_START)
        end_idx = existing.index(MARKER_END) + len(MARKER_END)
        # Consume trailing newline right after marker if present.
        if end_idx < len(existing) and existing[end_idx] == "\n":
            end_idx += 1
        updated = existing[:start_idx] + normalized + existing[end_idx:]
    elif "## Reproduce" in existing:
        anchor = existing.index("## Reproduce")
        prefix = existing[:anchor].rstrip("\n")
        suffix = existing[anchor:]
        updated = f"{prefix}\n\n{normalized}\n{suffix}"
    elif existing:
        updated = f"{existing.rstrip(chr(10))}\n\n{normalized}"
    else:
        updated = normalized

    atomic_write_text(target, updated, encoding="utf-8")


def write_receipt_artifacts(
    report: dict[str, Any],
    *,
    json_path: Path | str | None = None,
    markdown_path: Path | str | None = None,
    cli_command: str | None = None,
) -> dict[str, str]:
    """Write JSON and/or Markdown receipt artifacts atomically."""
    written: dict[str, str] = {}
    if json_path is not None:
        out_json = Path(json_path)
        atomic_write_json(out_json, report)
        written["json_path"] = str(out_json)
    if markdown_path is not None:
        out_md = Path(markdown_path)
        section_md = render_foom_receipt_markdown(report, cli_command=cli_command)
        update_foom_receipt_file(out_md, section_md)
        written["markdown_path"] = str(out_md)
    return written


def _parse_cmd_spec(raw: str, kind: str) -> dict[str, Any]:
    if "=" not in raw:
        raise ValueError(f"Expected NAME=CMD format, got {raw!r}")
    name, cmd_str = raw.split("=", 1)
    name = name.strip()
    parts = shlex.split(cmd_str.strip(), posix=(os.name != "nt"))
    if not name or not parts:
        raise ValueError(f"Invalid NAME=CMD specification: {raw!r}")
    return {"name": name, "command": parts, "kind": kind}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure native hook command latency and write FOOM receipts (#8346)."
    )
    parser.add_argument("--output-json", type=str, default=None, help="Output JSON receipt path.")
    parser.add_argument(
        "--update-markdown",
        type=str,
        default=None,
        help="Markdown file to update with the deterministic receipt block.",
    )
    parser.add_argument(
        "--target-ms",
        type=float,
        default=5.0,
        help="Warm p99 latency target in milliseconds (default: 5.0).",
    )
    parser.add_argument(
        "--cold-iterations",
        type=int,
        default=1,
        help="Number of cold iterations per spec (default: 1).",
    )
    parser.add_argument(
        "--warm-iterations",
        type=int,
        default=5,
        help="Number of warm iterations per spec (default: 5).",
    )
    parser.add_argument(
        "--honesty-tier",
        choices=VALID_HONESTY_TIERS,
        default="unit_verified",
        help="Honesty tier recorded in receipt (default: unit_verified).",
    )
    parser.add_argument(
        "--native-cmd",
        action="append",
        default=[],
        metavar="NAME=CMD",
        help="Repeatable native hook command spec.",
    )
    parser.add_argument(
        "--baseline-cmd",
        action="append",
        default=[],
        metavar="NAME=CMD",
        help="Repeatable baseline command spec.",
    )
    parser.add_argument(
        "--no-fail-on-regression",
        action="store_true",
        help="Return exit code 0 even when report status is REGRESSION.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for native hook latency reporting."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    args = parser.parse_args(args_list)

    specs: list[dict[str, Any]] = []
    for raw in args.native_cmd:
        specs.append(_parse_cmd_spec(raw, "native"))
    for raw in args.baseline_cmd:
        specs.append(_parse_cmd_spec(raw, "baseline"))

    if not specs:
        specs.append(
            {
                "name": "python_baseline",
                "command": [sys.executable, "-c", "pass"],
                "kind": "baseline",
            }
        )

    report = run_native_hook_latency_report(
        specs,
        target_ms=args.target_ms,
        honesty_tier=args.honesty_tier,
        cold_iterations=args.cold_iterations,
        warm_iterations=args.warm_iterations,
    )

    cli_command = "python -m fractalpus.benchmarks.native_hook_latency_report"
    if args_list:
        cli_command = f"{cli_command} {' '.join(args_list)}"

    write_receipt_artifacts(
        report,
        json_path=args.output_json,
        markdown_path=args.update_markdown,
        cli_command=cli_command,
    )

    if report["status"] != "PASS" and not args.no_fail_on_regression:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
