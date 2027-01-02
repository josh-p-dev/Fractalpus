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
    "ANTI_THEATER_SCRIPT_REL",
    "REACHABILITY_SCRIPT_REL",
    "format_anti_theater_failure",
    "format_reachability_failure",
    "make_skipped_anti_theater_verdict",
    "run_pre_pr_anti_theater_gate",
    "run_pre_pr_reachability_gate",
]

REACHABILITY_SCRIPT_REL = "scripts/reachability_gate.py"
ANTI_THEATER_SCRIPT_REL = "scripts/anti_theater_guard.py"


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


def _normalize_anti_theater_findings(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, Mapping):
            items.append(
                {
                    "rule": str(entry.get("rule") or "anti_theater"),
                    "file": str(entry.get("file") or entry.get("path") or "<unknown>"),
                    "line": int(entry.get("line") or 0),
                    "message": str(entry.get("message") or ""),
                }
            )
    return items


def _normalize_parse_errors(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    items: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, Mapping):
            items.append(
                {
                    "file": str(entry.get("file") or entry.get("path") or "<unknown>"),
                    "error": str(entry.get("error") or ""),
                }
            )
    return items


def _make_anti_theater_verdict(
    *,
    ok: bool | None,
    elapsed_ms: float,
    exit_code: int | None,
    findings: Sequence[Mapping[str, Any]],
    parse_errors: Sequence[Mapping[str, Any]],
    raw_summary: str,
    skipped: bool,
    skip_reason: str | None = None,
    organ_wiring_gate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    norm_findings = _normalize_anti_theater_findings(findings)
    norm_errors = _normalize_parse_errors(parse_errors)
    return {
        "ok": None if ok is None else bool(ok),
        "elapsed_ms": round(float(elapsed_ms), 2),
        "exit_code": int(exit_code) if exit_code is not None else None,
        "findings_count": len(norm_findings) + len(norm_errors),
        "findings": norm_findings,
        "parse_errors": norm_errors,
        "raw_summary": str(raw_summary),
        "skipped": bool(skipped),
        "skip_reason": str(skip_reason) if skip_reason else None,
        "organ_wiring_gate": (
            dict(organ_wiring_gate) if isinstance(organ_wiring_gate, Mapping) else None
        ),
    }


def make_skipped_anti_theater_verdict(
    *,
    skip_reason: str = "skip_anti_theater=True",
) -> dict[str, Any]:
    """Return an honest skipped verdict (never ``ok: True`` without execution)."""
    return _make_anti_theater_verdict(
        ok=None,
        elapsed_ms=0.0,
        exit_code=None,
        findings=[],
        parse_errors=[],
        raw_summary=f"anti_theater_gate skipped ({skip_reason})",
        skipped=True,
        skip_reason=skip_reason,
    )


def format_anti_theater_failure(verdict: Mapping[str, Any]) -> str:
    """Format exact ``file:line`` diagnostics from an anti-theater gate verdict."""
    findings = verdict.get("findings") or []
    parse_errors = verdict.get("parse_errors") or []
    parts: list[str] = []
    for item in findings[:10]:
        if isinstance(item, Mapping):
            loc = f"{item.get('file', '<unknown>')}:{item.get('line', 0)}"
            rule = item.get("rule", "anti_theater")
            msg = item.get("message", "")
            parts.append(f"{loc} [{rule}] {msg}".rstrip())
    for err in parse_errors[:5]:
        if isinstance(err, Mapping):
            parts.append(
                f"{err.get('file', '<unknown>')}:0 [parse_error] {err.get('error', '')}".rstrip()
            )
    if parts:
        remaining = max(0, (len(findings) + len(parse_errors)) - len(parts))
        suffix = f" (+{remaining} more)" if remaining else ""
        return f"Pre-PR anti-theater gate failed: {'; '.join(parts)}{suffix}"
    summary = str(verdict.get("raw_summary") or "").strip()
    if summary:
        return f"Pre-PR anti-theater gate failed: {summary}"
    exit_code = verdict.get("exit_code", 1)
    return f"Pre-PR anti-theater gate failed (exit_code={exit_code})."


def run_pre_pr_anti_theater_gate(
    repo_root: Path | str,
    *,
    base_ref: str | None = None,
    skip_anti_theater: bool = False,
    include_tests: bool = False,
    timeout_seconds: float = 30.0,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run ``scripts/anti_theater_guard.py`` in changed-file mode and return a verdict dict.

    Uses ``--git-diff`` (the guard's real incremental diff flag) and passes
    ``--base`` / ``--diff-base`` when ``base_ref`` is supplied so diff-scoped
    hygiene rules and the embedded ``ORGAN_WIRING_GATE`` run locally in one pass.
    Explicit ``skip_anti_theater=True`` or an absent script returns an honest
    skipped verdict (``skipped=True, ok=None``) — never ``ok=True`` without running.
    """
    if skip_anti_theater:
        return make_skipped_anti_theater_verdict(skip_reason="skip_anti_theater=True")

    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    script_path = root / ANTI_THEATER_SCRIPT_REL

    if not script_path.is_file():
        return make_skipped_anti_theater_verdict(
            skip_reason=f"{ANTI_THEATER_SCRIPT_REL} not present in target repo"
        )

    cmd = [
        sys.executable,
        "-B",
        str(script_path),
        "--repo-root",
        str(root),
        "--strict",
        "--json",
        "--git-diff",
    ]
    if base_ref:
        cmd.extend(["--base", str(base_ref), "--diff-base", str(base_ref)])
    if include_tests:
        cmd.append("--include-tests")

    exec_runner = runner if runner is not None else _default_runner
    try:
        proc = exec_runner(cmd, cwd=root, timeout_seconds=timeout_seconds)
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return _make_anti_theater_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=-1,
            findings=[],
            parse_errors=[],
            raw_summary=f"anti_theater_gate timed out after {timeout_seconds}s",
            skipped=False,
        )
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return _make_anti_theater_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=-1,
            findings=[],
            parse_errors=[],
            raw_summary=f"anti_theater_gate execution error: {exc}",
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
        return _make_anti_theater_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=exit_code,
            findings=[],
            parse_errors=[],
            raw_summary=f"invalid JSON from anti_theater_gate (exit={exit_code}): {detail}",
            skipped=False,
        )

    if not isinstance(payload, Mapping):
        return _make_anti_theater_verdict(
            ok=False,
            elapsed_ms=elapsed_ms,
            exit_code=exit_code,
            findings=[],
            parse_errors=[],
            raw_summary=f"unexpected JSON payload type from anti_theater_gate (exit={exit_code})",
            skipped=False,
        )

    raw_findings = _normalize_anti_theater_findings(payload.get("findings"))
    raw_parse_errors = _normalize_parse_errors(payload.get("parse_errors"))
    wiring_gate = payload.get("organ_wiring_gate")
    wiring_ok = (
        bool(wiring_gate.get("passed", False))
        if isinstance(wiring_gate, Mapping)
        else True
    )
    tdd_gate = payload.get("tdd_slop_guard")
    tdd_ok = (
        bool(tdd_gate.get("passed", False))
        if isinstance(tdd_gate, Mapping)
        else True
    )
    if isinstance(tdd_gate, Mapping) and not tdd_ok:
        raw_findings.extend(_normalize_anti_theater_findings(tdd_gate.get("findings")))

    ok = (
        exit_code == 0
        and not raw_findings
        and not raw_parse_errors
        and wiring_ok
        and tdd_ok
    )
    status = "PASS" if ok else "FAIL"
    scanned = payload.get("scanned_files")
    summary_parts = [f"anti_theater_gate: {status}"]
    if scanned is not None:
        summary_parts.append(f"scanned={scanned}")
    summary_parts.append(f"findings={len(raw_findings) + len(raw_parse_errors)}")
    if not ok and raw_findings:
        sample = ", ".join(
            f"{item['file']}:{item['line']}[{item['rule']}]" for item in raw_findings[:5]
        )
        suffix = f" (+{len(raw_findings) - 5} more)" if len(raw_findings) > 5 else ""
        summary_parts.append(f"violations=[{sample}{suffix}]")
    elif not ok and not raw_findings and stderr:
        summary_parts.append(f"stderr={stderr[:200]}")

    return _make_anti_theater_verdict(
        ok=ok,
        elapsed_ms=elapsed_ms,
        exit_code=exit_code,
        findings=raw_findings if not ok else [],
        parse_errors=raw_parse_errors if not ok else [],
        raw_summary=" | ".join(summary_parts),
        skipped=False,
        organ_wiring_gate=wiring_gate if isinstance(wiring_gate, Mapping) else None,
    )
