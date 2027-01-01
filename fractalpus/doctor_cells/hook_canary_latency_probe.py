"""Live subprocess latency & broken-hook auto-remediation probe for doctor hooks canary."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}


DEFAULT_LATENCY_BUDGET_MS = 5000.0
DEFAULT_HOOK_TIMEOUT_S = 10.0

_MISSING_BINARY_MARKERS = (
    "is not recognized as an internal or external command",
    "command not found",
    "not found",
    "no such file or directory",
    "cannot find the file specified",
)


@dataclass
class HookCanaryLatencyReport:
    """Measured latency percentiles, broken hook diagnostics, and remediation commands."""

    ok: bool
    p50_ms: float
    p95_ms: float
    max_ms: float
    budget_ms: float
    latency_budget_exceeded: bool
    broken_hooks: list[dict[str, Any]] = field(default_factory=list)
    remediation_commands: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile over non-empty ascending values."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 3)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = rank - lo
    value = sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])
    return round(value, 3)


def _extract_hook_specs(hooks_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten supported ``hooks.json`` layouts into runnable hook specifications."""
    specs: list[dict[str, Any]] = []
    if not isinstance(hooks_config, dict):
        return specs

    def _append_item(
        *,
        entry: str,
        event: str,
        item: dict[str, Any],
        default_matcher: str = "",
    ) -> None:
        matcher = str(item.get("matcher") or default_matcher or event or entry or "*")
        raw_timeout = item.get("timeout")
        timeout_s = (
            float(raw_timeout)
            if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and float(raw_timeout) > 0
            else None
        )
        command = item.get("command")
        if isinstance(command, str) and command.strip():
            specs.append(
                {
                    "entry": entry,
                    "event": event,
                    "matcher": matcher,
                    "command": command,
                    "timeout": timeout_s,
                }
            )
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, dict):
                    _append_item(
                        entry=entry,
                        event=event,
                        item=sub,
                        default_matcher=matcher,
                    )

    for top_key, top_val in hooks_config.items():
        if isinstance(top_val, list):
            # Event-keyed layout: {"PreToolUse": [{"matcher": ..., "command": ...}]}
            for item in top_val:
                if isinstance(item, dict):
                    _append_item(entry=top_key, event=top_key, item=item)
        elif isinstance(top_val, dict):
            if top_val.get("enabled") is False:
                continue
            if isinstance(top_val.get("command"), str) and top_val["command"].strip():
                _append_item(entry=top_key, event=top_key, item=top_val)
                continue
            for sub_key, sub_val in top_val.items():
                if not isinstance(sub_val, list):
                    continue
                for item in sub_val:
                    if isinstance(item, dict):
                        _append_item(entry=top_key, event=sub_key, item=item)
    return specs


def _is_missing_binary(returncode: int, stderr_text: str) -> bool:
    """Return True when subprocess failure indicates a missing executable."""
    if returncode in (127, 9009):
        return True
    lower = stderr_text.lower()
    return any(marker in lower for marker in _MISSING_BINARY_MARKERS)


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate a timed-out subprocess cleanly without leaving hanging children."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.communicate(timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass


def _run_hook_subprocess(
    command: str,
    *,
    timeout_s: float,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    payload: bytes = b"{}",
) -> tuple[float, int | None, str, str]:
    """Execute one hook command as a real subprocess and return timing + outcome.

    Returns ``(latency_ms, exit_code, reason, detail)``.
    ``reason`` is ``"ok"``, ``"missing_binary"``, ``"timeout"``, or ``"non_zero_exit"``.
    """
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": True,
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        **windows_silent_subprocess_kwargs(),
    }

    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(command, **popen_kwargs)
    except FileNotFoundError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return elapsed_ms, None, "missing_binary", str(exc)
    except OSError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return elapsed_ms, None, "missing_binary", str(exc)

    try:
        _stdout, stderr = proc.communicate(input=payload, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return elapsed_ms, None, "timeout", f"hook exceeded timeout of {timeout_s}s"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    stderr_text = (stderr or b"").decode("utf-8", errors="replace").strip()
    if proc.returncode == 0:
        return elapsed_ms, 0, "ok", ""
    if _is_missing_binary(proc.returncode, stderr_text):
        return elapsed_ms, proc.returncode, "missing_binary", stderr_text or f"exit code {proc.returncode}"
    return elapsed_ms, proc.returncode, "non_zero_exit", stderr_text or f"exit code {proc.returncode}"


def _build_remediation_commands(
    broken_hooks: list[dict[str, Any]],
    *,
    latency_budget_exceeded: bool,
    budget_ms: float,
    p95_ms: float,
) -> list[str]:
    """Generate deduplicated runnable remediation commands for failures and breaches."""
    commands: list[str] = []

    def _add(cmd: str) -> None:
        if cmd and cmd not in commands:
            commands.append(cmd)

    reasons = {str(item.get("reason") or "") for item in broken_hooks}
    if "missing_binary" in reasons:
        _add("fractalpus upgrade --local-main")
    if "non_zero_exit" in reasons or "timeout" in reasons:
        _add("fractalpus doctor --check hooks.stripped_path_canary")
    for item in broken_hooks:
        matcher = str(item.get("matcher") or "*")
        raw_cmd = str(item.get("command") or "").strip()
        if raw_cmd:
            quoted_matcher = shlex.quote(matcher) if os.name != "nt" else f'"{matcher}"'
            _add(f"# Inspect failing hook matcher {quoted_matcher}: {raw_cmd}")
    if latency_budget_exceeded:
        _add(
            f"fractalpus doctor --check hooks.latency_probe "
            f"# p95={p95_ms:.1f}ms exceeded budget={budget_ms:.1f}ms"
        )
    return commands


def probe_hook_canary_latency(
    hooks_config: dict[str, Any],
    *,
    budget_ms: float = DEFAULT_LATENCY_BUDGET_MS,
    timeout_s: float | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    payload: bytes = b"{}",
) -> HookCanaryLatencyReport:
    """Execute hooks via real subprocesses and measure latency and breakage."""
    specs = _extract_hook_specs(hooks_config)
    latencies_ms: list[float] = []
    broken_hooks: list[dict[str, Any]] = []

    for spec in specs:
        effective_timeout = (
            float(timeout_s)
            if timeout_s is not None
            else (spec["timeout"] if spec["timeout"] is not None else DEFAULT_HOOK_TIMEOUT_S)
        )
        latency_ms, exit_code, reason, detail = _run_hook_subprocess(
            spec["command"],
            timeout_s=effective_timeout,
            cwd=cwd,
            env=env,
            payload=payload,
        )
        latencies_ms.append(latency_ms)
        if reason != "ok":
            broken_hooks.append(
                {
                    "entry": spec["entry"],
                    "event": spec["event"],
                    "matcher": spec["matcher"],
                    "reason": reason,
                    "exit_code": exit_code,
                    "error": detail,
                    "latency_ms": latency_ms,
                    "command": spec["command"],
                }
            )

    sorted_latencies = sorted(latencies_ms)
    p50_ms = _percentile(sorted_latencies, 50.0)
    p95_ms = _percentile(sorted_latencies, 95.0)
    max_ms = round(sorted_latencies[-1], 3) if sorted_latencies else 0.0
    latency_budget_exceeded = bool(sorted_latencies and p95_ms > float(budget_ms))
    ok = (not broken_hooks) and (not latency_budget_exceeded)
    remediation_commands = (
        []
        if ok
        else _build_remediation_commands(
            broken_hooks,
            latency_budget_exceeded=latency_budget_exceeded,
            budget_ms=float(budget_ms),
            p95_ms=p95_ms,
        )
    )

    return HookCanaryLatencyReport(
        ok=ok,
        p50_ms=p50_ms,
        p95_ms=p95_ms,
        max_ms=max_ms,
        budget_ms=round(float(budget_ms), 3),
        latency_budget_exceeded=latency_budget_exceeded,
        broken_hooks=broken_hooks,
        remediation_commands=remediation_commands,
    )
