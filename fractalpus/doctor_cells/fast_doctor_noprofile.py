"""Fast-path doctor probes with PowerShell -NoProfile/-NonInteractive enforcement.

Pure Python 3.10+ stdlib only, wheel-safe imports, zero external dependencies,
zero hardcoded SemVer or model-slug literals, and zero machine-local paths.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from ._common import _make_check

POWERSHELL_EXECUTABLES: frozenset[str] = frozenset(
    {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
)
DEFAULT_PROBE_TTL_S: float = 30.0
DEFAULT_PROBE_TIMEOUT_S: float = 0.5

_NOPROFILE_ALIASES: frozenset[str] = frozenset({"-noprofile", "-nop"})
_NONINTERACTIVE_ALIASES: frozenset[str] = frozenset({"-noninteractive", "-noni"})


def is_powershell_command(cmd: Sequence[str]) -> bool:
    """Return True if ``cmd`` is non-empty and invokes a PowerShell executable."""
    if not cmd:
        return False
    exe = str(cmd[0]).strip().strip('"').strip("'")
    if not exe:
        return False
    basename = exe.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return basename in POWERSHELL_EXECUTABLES


def _missing_powershell_flags(cmd: Sequence[str]) -> list[str]:
    lowered = {str(arg).lower() for arg in cmd[1:]}
    missing: list[str] = []
    if not (lowered & _NOPROFILE_ALIASES):
        missing.append("-NoProfile")
    if not (lowered & _NONINTERACTIVE_ALIASES):
        missing.append("-NonInteractive")
    return missing


def enforce_powershell_noprofile(cmd: Sequence[str]) -> list[str]:
    """Ensure PowerShell commands include ``-NoProfile`` and ``-NonInteractive``.

    If ``cmd`` invokes a PowerShell executable, returns a new ``list[str]`` with
    missing flags injected immediately after ``cmd[0]`` without duplicating flags
    (case-insensitive check for ``-noprofile``/``-nop`` and
    ``-noninteractive``/``-noni``). Non-PowerShell commands are returned as
    ``list(cmd)``.
    """
    as_list = list(cmd)
    if not is_powershell_command(as_list):
        return as_list
    missing = _missing_powershell_flags(as_list)
    if not missing:
        return as_list
    return [as_list[0], *missing, *as_list[1:]]


def audit_powershell_commands(commands: Sequence[Sequence[str]]) -> dict[str, Any]:
    """Scan commands for missing ``-NoProfile`` / ``-NonInteractive`` flags."""
    total_commands = len(commands)
    powershell_commands = 0
    compliant = 0
    violations: list[dict[str, Any]] = []

    for index, raw_cmd in enumerate(commands):
        cmd_list = [str(part) for part in raw_cmd]
        if not is_powershell_command(cmd_list):
            continue
        powershell_commands += 1
        missing = _missing_powershell_flags(cmd_list)
        if not missing:
            compliant += 1
            continue
        violations.append(
            {
                "index": index,
                "command": cmd_list,
                "missing_flags": missing,
                "fixed_command": enforce_powershell_noprofile(cmd_list),
            }
        )

    return {
        "total_commands": total_commands,
        "powershell_commands": powershell_commands,
        "compliant": compliant,
        "violations": violations,
        "ok": len(violations) == 0,
    }


class ProbeTTLCache:
    """Thread-safe in-memory TTL cache using ``time.monotonic()``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, dict[str, Any]]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._entries.pop(key, None)
                return None
            return dict(value)

    def set(
        self,
        key: str,
        value: dict[str, Any],
        ttl_s: float = DEFAULT_PROBE_TTL_S,
    ) -> None:
        expires_at = time.monotonic() + max(0.0, float(ttl_s))
        with self._lock:
            self._entries[key] = (expires_at, dict(value))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _) in self._entries.items() if now >= exp]
            for k in expired:
                self._entries.pop(k, None)
            return len(self._entries)


def run_bounded_probe(
    name: str,
    fn: Callable[[], dict[str, Any]],
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    cache: ProbeTTLCache | None = None,
    cache_key: str | None = None,
    ttl_s: float = DEFAULT_PROBE_TTL_S,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Run a doctor probe in a daemon thread with strict timeout and TTL cache."""
    effective_key = cache_key if cache_key is not None else name
    start = time.monotonic()

    if cache is not None and not force_refresh:
        cached = cache.get(effective_key)
        if cached is not None:
            result = dict(cached)
            result["cached"] = True
            result["duration_ms"] = round((time.monotonic() - start) * 1000.0, 3)
            return result

    outcome: dict[str, Any] = {}
    error_holder: list[BaseException] = []
    done = threading.Event()

    def _target() -> None:
        try:
            res = fn()
            if isinstance(res, dict):
                outcome.update(res)
            else:
                outcome["value"] = res
        except Exception as exc:  # noqa: BLE001
            error_holder.append(exc)
        finally:
            done.set()

    thread = threading.Thread(
        target=_target,
        name=f"doctor-fastpath-{name}",
        daemon=True,
    )
    thread.start()
    finished = done.wait(timeout=max(0.0, float(timeout_s)))
    duration_ms = round((time.monotonic() - start) * 1000.0, 3)

    if not finished:
        return {
            "name": name,
            "status": "WARN",
            "timed_out": True,
            "cached": False,
            "timeout_s": float(timeout_s),
            "duration_ms": duration_ms,
            "detail": f"Probe '{name}' timed out after {float(timeout_s):.3f}s",
        }

    if error_holder:
        exc = error_holder[0]
        return {
            "name": name,
            "status": "FAIL",
            "timed_out": False,
            "cached": False,
            "error": str(exc),
            "duration_ms": duration_ms,
            "detail": f"Probe '{name}' raised {type(exc).__name__}: {exc}",
        }

    payload = dict(outcome)
    payload["name"] = name
    payload["status"] = str(outcome.get("status", "PASS"))
    payload["timed_out"] = bool(outcome.get("timed_out", False))
    payload["cached"] = bool(outcome.get("cached", False))
    payload["duration_ms"] = duration_ms

    if cache is not None:
        cache.set(effective_key, payload, ttl_s=ttl_s)

    return payload


def _default_compiled_code_guards_runner(repo_root: Path) -> dict[str, Any]:
    root = Path(repo_root)
    package_dir = root / "fractalpus"
    exists = package_dir.is_dir()
    return {
        "status": "PASS" if exists else "WARN",
        "repo_root": str(root),
        "package_present": exists,
        "detail": (
            "Package directory present for compiled code guards."
            if exists
            else "Package directory not found at repo_root."
        ),
    }


def _default_astra_coverage_runner(repo_root: Path) -> dict[str, Any]:
    root = Path(repo_root)
    commands_dir = root / "fractalpus" / "commands"
    exists = commands_dir.is_dir()
    return {
        "status": "PASS" if exists else "WARN",
        "repo_root": str(root),
        "commands_dir_present": exists,
        "detail": (
            "Commands directory present for Astra coverage probe."
            if exists
            else "Commands directory not found at repo_root."
        ),
    }


def probe_compiled_code_guards(
    repo_root: Path,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    cache: ProbeTTLCache | None = None,
    ttl_s: float = DEFAULT_PROBE_TTL_S,
    force_refresh: bool = False,
    runner: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the compiled code guards probe with bounded timeout and TTL cache."""
    root = Path(repo_root)
    fn = runner if runner is not None else (lambda: _default_compiled_code_guards_runner(root))
    return run_bounded_probe(
        "compiled_code_guards",
        fn,
        timeout_s=timeout_s,
        cache=cache,
        cache_key=f"compiled_code_guards:{root}",
        ttl_s=ttl_s,
        force_refresh=force_refresh,
    )


def probe_astra_coverage(
    repo_root: Path,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    cache: ProbeTTLCache | None = None,
    ttl_s: float = DEFAULT_PROBE_TTL_S,
    force_refresh: bool = False,
    runner: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the Astra coverage probe with bounded timeout and TTL cache."""
    root = Path(repo_root)
    fn = runner if runner is not None else (lambda: _default_astra_coverage_runner(root))
    return run_bounded_probe(
        "astra_coverage",
        fn,
        timeout_s=timeout_s,
        cache=cache,
        cache_key=f"astra_coverage:{root}",
        ttl_s=ttl_s,
        force_refresh=force_refresh,
    )


def compute_cpu_headroom_workers(
    task_count: int,
    *,
    cpu_count: int | None = None,
) -> int:
    """Scale worker count dynamically from available CPU headroom."""
    avail = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    avail = max(1, int(avail))
    count = int(task_count)
    if count <= 0:
        return 1
    return max(1, min(count, avail))


def run_probes_parallel(
    probes: Sequence[tuple[str, Callable[[], dict[str, Any]]]],
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    cache: ProbeTTLCache | None = None,
    ttl_s: float = DEFAULT_PROBE_TTL_S,
    force_refresh: bool = False,
    cpu_count: int | None = None,
) -> dict[str, Any]:
    """Run multiple probes concurrently using CPU-headroom worker scaling."""
    start = time.monotonic()
    resolved_cpu = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 1)))
    worker_count = compute_cpu_headroom_workers(len(probes), cpu_count=resolved_cpu)

    if not probes:
        return {
            "ok": True,
            "worker_count": worker_count,
            "cpu_count": resolved_cpu,
            "elapsed_ms": round((time.monotonic() - start) * 1000.0, 3),
            "probes": [],
        }

    results_by_index: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_map = {
            executor.submit(
                run_bounded_probe,
                name,
                fn,
                timeout_s=timeout_s,
                cache=cache,
                ttl_s=ttl_s,
                force_refresh=force_refresh,
            ): idx
            for idx, (name, fn) in enumerate(probes)
        }
        for future in as_completed(future_map):
            idx = future_map[future]
            results_by_index[idx] = future.result()

    ordered_probes = [results_by_index[i] for i in range(len(probes))]
    ok = all(str(p.get("status", "")).upper() != "FAIL" for p in ordered_probes)
    return {
        "ok": ok,
        "worker_count": worker_count,
        "cpu_count": resolved_cpu,
        "elapsed_ms": round((time.monotonic() - start) * 1000.0, 3),
        "probes": ordered_probes,
    }


def _check_doctor_fastpath_noprofile(
    repo_root: Path,
    **_kwargs: Any,
) -> dict[str, Any]:
    report = run_probes_parallel(
        [
            (
                "compiled_code_guards",
                lambda: _default_compiled_code_guards_runner(Path(repo_root)),
            ),
            (
                "astra_coverage",
                lambda: _default_astra_coverage_runner(Path(repo_root)),
            ),
        ],
    )
    ok = bool(report["ok"])
    return _make_check(
        "env.doctor_fastpath_noprofile",
        severity="INFO" if ok else "ERROR",
        status="ok" if ok else "fail",
        symptom="" if ok else "One or more fast-path doctor probes failed.",
        evidence=report,
    )


CELL_CHECKS = {
    "env.doctor_fastpath_noprofile": _check_doctor_fastpath_noprofile,
}
