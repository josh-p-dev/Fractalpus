"""Reusable pre-PR AST live-reachability gate cell for SmartScript dispatch.

Pure Python 3.10+ stdlib. Invokes ``scripts/reachability_gate.py`` in a
subprocess (or an injected runner for deterministic unit tests), parses its
JSON output, skips cleanly on non-Fractalpus repos where the script is absent,
and fails closed whenever the script is present and reports failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "REACHABILITY_SCRIPT_REL",
    "format_reachability_failure",
    "run_pre_pr_reachability_gate",
]

REACHABILITY_SCRIPT_REL = "scripts/reachability_gate.py"


def _make_verdict(
    *,
    ok: bool,
    elapsed_ms: float,
    exit_code: int,
    unreachable_modules: Sequence[str],
    raw_summary: str,
    skipped: bool,
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "elapsed_ms": round(float(elapsed_ms), 2),
        "exit_code": int(exit_code),
        "unreachable_modules": [str(m) for m in unreachable_modules],
        "raw_summary": str(raw_summary),
        "skipped": bool(skipped),
    }


def _extract_unreachable_modules(payload: Mapping[str, Any]) -> list[str]:
    """Return the relevant failing/unreachable module list from gate JSON."""
    mode = str(payload.get("mode") or "")
    if mode == "diff":
        raw = payload.get("unwired_new_modules")
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            items = [str(x) for x in raw if x]
            if items:
                return items
        violations = payload.get("violations")
        if isinstance(violations, Sequence) and not isinstance(violations, (str, bytes)):
            return [
                str(v["path"])
                for v in violations
                if isinstance(v, Mapping) and v.get("path")
            ]
        return []

    raw = payload.get("unreachable_modules")
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [str(x) for x in raw if x]
    raw_new = payload.get("unwired_new_modules")
    if isinstance(raw_new, Sequence) and not isinstance(raw_new, (str, bytes)):
        return [str(x) for x in raw_new if x]
    return []


def _summarize_payload(payload: Mapping[str, Any], *, ok: bool, unreachable: list[str]) -> str:
    mode = str(payload.get("mode") or "unknown")
    status = "PASS" if ok else "FAIL"
    reachable = payload.get("reachable_count")
    total = payload.get("total_modules")
    parts = [f"reachability_gate ({mode}): {status}"]
    if reachable is not None and total is not None:
        parts.append(f"{reachable}/{total} reachable")
    if not ok and unreachable:
        sample = ", ".join(unreachable[:5])
        suffix = f" (+{len(unreachable) - 5} more)" if len(unreachable) > 5 else ""
        parts.append(f"unreachable=[{sample}{suffix}]")
    return " | ".join(parts)


def format_reachability_failure(verdict: Mapping[str, Any]) -> str:
    """Format a clear fail-closed diagnostic message from a reachability verdict."""
    modules = verdict.get("unreachable_modules") or []
    summary = str(verdict.get("raw_summary") or "").strip()
    if modules:
        mod_list = ", ".join(str(m) for m in modules)
        return f"Pre-PR reachability gate failed: unreachable/unwired modules: {mod_list}"
    if summary:
        return f"Pre-PR reachability gate failed: {summary}"
    exit_code = verdict.get("exit_code", 1)
    return f"Pre-PR reachability gate failed (exit_code={exit_code})."


def _default_runner(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_seconds: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        check=False,
    )


def run_pre_pr_reachability_gate(
    repo_root: Path | str,
    *,
    base_ref: str | None = None,
    timeout_seconds: float = 15.0,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run ``scripts/reachability_gate.py`` and return a structured verdict dict.

    Skips cleanly (``ok=True, skipped=True``) when the script does not exist in
    ``repo_root`` (e.g. a downstream non-Fractalpus repository). Fails closed
    whenever the script exists and exits non-zero, times out, errors, or emits
    invalid JSON.
    """
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    script_path = root / REACHABILITY_SCRIPT_REL

    if not script_path.is_file():
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return _make_verdict(
            ok=True,
            elapsed_ms=elapsed_ms,
            exit_code=0,
            unreachable_modules=[],
            raw_summary=f"{REACHABILITY_SCRIPT_REL} not present in target repo; skipped",
            skipped=True,
        )

    cmd = [sys.executable, str(script_path), "--repo-root", str(root), "--json"]
    if base_ref:
        cmd.extend(["--base", str(base_ref)])

    exec_runner = runner if runner is not None else _default_runner
    try:
        proc = exec_runner(cmd, cwd=root, timeout_seconds=timeout_seconds)
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return _make_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=-1,
            unreachable_modules=[],
            raw_summary=f"reachability_gate timed out after {timeout_seconds}s",
            skipped=False,
        )
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return _make_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=-1,
            unreachable_modules=[],
            raw_summary=f"reachability_gate execution error: {exc}",
            skipped=False,
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    exit_code = int(getattr(proc, "returncode", 1))
    stdout = str(getattr(proc, "stdout", "") or "")
    stderr = str(getattr(proc, "stderr", "") or "").strip()

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        detail = stderr or stdout.strip()[:240] or str(exc)
        return _make_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=exit_code,
            unreachable_modules=[],
            raw_summary=f"invalid JSON from reachability_gate (exit={exit_code}): {detail}",
            skipped=False,
        )

    if not isinstance(payload, Mapping):
        return _make_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=exit_code,
            unreachable_modules=[],
            raw_summary=f"unexpected JSON payload type from reachability_gate (exit={exit_code})",
            skipped=False,
        )

    payload_ok = bool(payload.get("ok", exit_code == 0))
    ok = (exit_code == 0) and payload_ok
    raw_elapsed = payload.get("elapsed_ms")
    reported_elapsed = float(raw_elapsed) if isinstance(raw_elapsed, (int, float)) else elapsed_ms
    unreachable = _extract_unreachable_modules(payload)
    summary = _summarize_payload(payload, ok=ok, unreachable=unreachable)
    if not ok and not unreachable and stderr:
        summary = f"{summary} | stderr={stderr[:200]}"

    return _make_verdict(
        ok=ok,
        elapsed_ms=reported_elapsed,
        exit_code=exit_code,
        unreachable_modules=unreachable if not ok else [],
        raw_summary=summary,
        skipped=False,
    )
