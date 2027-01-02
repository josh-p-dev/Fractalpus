"""Bridge between Python SmartScripts and the compiled Blood ``smartscript_runner`` binary."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "smartscript.v2"
ENV_RUNNER_BIN = "FRACTALPUS_SMARTSCRIPT_RUNNER_BIN"

_CANON_LAW_1_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (
    "blender --background",
    "reaper -renderproject",
    "fluidsynth",
    "wm_settext",
    "runtime.evaluate",
)

_RELATIVE_RUNNER_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native/smartscript_runner/target/release/smartscript_runner.exe",
    "fractalpus-native/smartscript_runner/target/release/smartscript_runner",
    "fractalpus-native/smartscript_runner/target/debug/smartscript_runner.exe",
    "fractalpus-native/smartscript_runner/target/debug/smartscript_runner",
    "fractalpus-native/smartscript_runner/smartscript_runner.exe",
    "fractalpus-native/smartscript_runner/smartscript_runner",
    "fractalpus-native/smartscript_runner/main.exe",
    "fractalpus-native/smartscript_runner/main",
    "fractalpus-native/smartscript_runner/.blood/build/smartscript_runner.exe",
    "fractalpus-native/smartscript_runner/.blood/build/smartscript_runner",
    "fractalpus-native/smartscript_runner/.blood/build/release/smartscript_runner.exe",
    "fractalpus-native/smartscript_runner/.blood/build/release/smartscript_runner",
)

_REQUIRED_RESULT_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "ok",
        "workflow_id",
        "execution_order",
        "waves",
        "steps",
    }
)

_REQUIRED_BENCH_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "ok",
        "workflow_id",
        "iterations",
        "total_us",
    }
)


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_smartscript_runner_binary_with_reason(
    repo_root: Path | str | None = None,
) -> tuple[Path | None, str]:
    """Resolve the compiled runner binary path and source/failure reason.

    Resolution order:
    1. ``FRACTALPUS_SMARTSCRIPT_RUNNER_BIN`` env override (when existing file).
    2. ``<repo_root>/.ops/native/fractalpus-native(.exe)`` when SHA-256 verified
       against ``SHA256SUMS.txt`` (fails closed on missing/tampered manifest).
    3. Legacy relative ``smartscript_runner`` build paths under ``repo_root``.
    4. ``PATH`` lookup for ``smartscript_runner``.
    """
    env_override = os.environ.get(ENV_RUNNER_BIN, "").strip()
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate.resolve(), "env"

    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    from fractalpus.bus.native_dispatch import resolve_verified_ops_native_binary

    ops_bin, ops_reason = resolve_verified_ops_native_binary(repo_root=root)
    if ops_bin is not None:
        return ops_bin, "ops_native_verified"
    if ops_reason != "native_binary_not_found":
        return None, ops_reason

    for rel in _RELATIVE_RUNNER_CANDIDATES:
        candidate = root / rel
        if candidate.is_file():
            return candidate.resolve(), "relative_candidate"

    which_hit = shutil.which("smartscript_runner")
    if which_hit:
        candidate = Path(which_hit)
        if candidate.is_file():
            return candidate.resolve(), "path"

    return None, "native_binary_not_found"


def resolve_smartscript_runner_binary(
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve the compiled Blood ``smartscript_runner`` binary path, if available."""
    binary, _reason = resolve_smartscript_runner_binary_with_reason(repo_root=repo_root)
    return binary


def _available_ram_mb() -> int | None:
    """Query live available physical RAM in MiB from the OS."""
    if os.name == "nt":
        try:

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return int(stat.ullAvailPhys // (1024 * 1024))
        except (AttributeError, OSError, ValueError):
            return None

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) // 1024
        except (OSError, ValueError):
            return None

    return None


def compute_os_headroom_parallelism(
    step_count: int | None = None,
    per_step_mb: int = 32,
) -> dict[str, Any]:
    """Compute step parallelism dynamically from live CPU count and available RAM."""
    cpu_count = os.cpu_count() or 1
    avail_ram_mb = _available_ram_mb()
    step_mem = per_step_mb if per_step_mb > 0 else 1

    if avail_ram_mb is not None and avail_ram_mb > 0:
        ram_budget = max(1, avail_ram_mb // step_mem)
        recommended = min(cpu_count, ram_budget)
        ram_source = "live_os"
    else:
        ram_budget = None
        recommended = cpu_count
        ram_source = "unavailable_cpu_only"

    if step_count is not None and step_count > 0:
        recommended = min(recommended, step_count)

    recommended = max(1, recommended)
    return {
        "cpu_count": cpu_count,
        "available_ram_mb": avail_ram_mb,
        "per_step_mb": step_mem,
        "ram_budget_steps": ram_budget,
        "ram_source": ram_source,
        "recommended_parallelism": recommended,
    }


def build_sample_dag(step_count: int = 4) -> dict[str, Any]:
    """Build a deterministic sample SmartScript DAG payload for validation/bench."""
    count = step_count if step_count > 0 else 1
    steps: list[dict[str, Any]] = []
    for idx in range(count):
        step_id = f"step_{idx}"
        depends_on: list[str] = []
        if idx > 0:
            depends_on = [f"step_{idx - 1}"]
        steps.append(
            {
                "id": step_id,
                "kind": "noop",
                "depends_on": depends_on,
                "command": "",
                "payload": f"sample_payload_{idx}",
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": f"sample_dag_{count}",
        "dry_run": False,
        "iterations": 1,
        "steps": steps,
    }


def _normalize_dag_payload(
    dag: dict[str, Any],
    *,
    dry_run: bool = False,
    iterations: int = 1,
) -> dict[str, Any]:
    raw_steps = dag.get("steps", [])
    steps: list[dict[str, Any]] = []
    if isinstance(raw_steps, list):
        for item in raw_steps:
            if not isinstance(item, dict):
                continue
            deps = item.get("depends_on", [])
            steps.append(
                {
                    "id": str(item.get("id", "")),
                    "kind": str(item.get("kind", "noop")),
                    "depends_on": [str(d) for d in deps] if isinstance(deps, list) else [],
                    "command": str(item.get("command", "")),
                    "payload": str(item.get("payload", "")),
                }
            )
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": str(dag.get("workflow_id", "smartscript_workflow")),
        "dry_run": bool(dry_run),
        "iterations": int(iterations),
        "steps": steps,
    }


def _check_canon_law_1(steps: list[dict[str, Any]]) -> str | None:
    """Return a violation message if any step command breaks Canon Law 1."""
    for step in steps:
        command = str(step.get("command", ""))
        lowered = command.lower()
        for forbidden in _CANON_LAW_1_FORBIDDEN_SUBSTRINGS:
            if forbidden in lowered:
                return (
                    f"Step '{step.get('id', '')}' violates Canon Law 1 "
                    f"(forbidden hollow GUI bypass token '{forbidden}')."
                )
    return None


def _toposort_waves(
    steps: list[dict[str, Any]],
) -> tuple[list[str], list[list[str]], str | None, str | None]:
    """Run deterministic Kahn's topological sort producing execution order and waves."""
    by_id: dict[str, dict[str, Any]] = {}
    for step in steps:
        step_id = str(step.get("id", "")).strip()
        if not step_id:
            return [], [], "Step is missing a non-empty 'id'.", "INVALID_STEP_ID"
        if step_id in by_id:
            return [], [], f"Duplicate step id '{step_id}'.", "DUPLICATE_STEP_ID"
        by_id[step_id] = step

    indegree: dict[str, int] = {sid: 0 for sid in by_id}
    dependents: dict[str, list[str]] = {sid: [] for sid in by_id}

    for sid, step in by_id.items():
        seen_deps: set[str] = set()
        for dep in step.get("depends_on", []):
            dep_id = str(dep)
            if dep_id not in by_id:
                return (
                    [],
                    [],
                    f"Step '{sid}' depends on unknown step '{dep_id}'.",
                    "MISSING_DEPENDENCY",
                )
            if dep_id == sid:
                return [], [], f"Step '{sid}' depends on itself.", "CYCLE_DETECTED"
            if dep_id in seen_deps:
                continue
            seen_deps.add(dep_id)
            indegree[sid] += 1
            dependents[dep_id].append(sid)

    ready: deque[str] = deque(sorted(sid for sid, deg in indegree.items() if deg == 0))
    execution_order: list[str] = []
    waves: list[list[str]] = []

    while ready:
        wave = sorted(ready)
        ready.clear()
        waves.append(wave)
        next_ready: list[str] = []
        for sid in wave:
            execution_order.append(sid)
            for nxt in dependents[sid]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    next_ready.append(nxt)
        ready.extend(sorted(next_ready))

    if len(execution_order) != len(by_id):
        return [], [], "Cycle detected in SmartScript DAG.", "CYCLE_DETECTED"

    return execution_order, waves, None, None


def _python_execute_dag(
    payload: dict[str, Any],
    *,
    mode: str,
    fallback_reason: str,
) -> dict[str, Any]:
    """Deterministic pure-Python validator and step executor."""
    t0 = time.perf_counter_ns()
    workflow_id = str(payload.get("workflow_id", "smartscript_workflow"))
    dry_run = bool(payload.get("dry_run", False))
    steps: list[dict[str, Any]] = list(payload.get("steps", []))
    headroom = compute_os_headroom_parallelism(step_count=len(steps))

    canon_error = _check_canon_law_1(steps)
    if canon_error is not None:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
            "workflow_id": workflow_id,
            "execution_order": [],
            "waves": [],
            "steps": [],
            "elapsed_us": (time.perf_counter_ns() - t0) // 1000,
            "error": canon_error,
            "error_code": "CANON_LAW_1_VIOLATION",
            "os_headroom": headroom,
        }

    execution_order, waves, err, err_code = _toposort_waves(steps)
    if err is not None:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "backend": "python_fallback",
            "fallback_reason": fallback_reason,
            "workflow_id": workflow_id,
            "execution_order": [],
            "waves": [],
            "steps": [],
            "elapsed_us": (time.perf_counter_ns() - t0) // 1000,
            "error": err,
            "error_code": err_code or "INVALID_DAG",
            "os_headroom": headroom,
        }

    step_map = {str(s["id"]): s for s in steps}
    step_results: list[dict[str, Any]] = []
    overall_ok = True
    first_error = ""
    first_error_code = ""

    for sid in execution_order:
        st0 = time.perf_counter_ns()
        step = step_map[sid]
        kind = str(step.get("kind", "noop"))
        if mode == "validate":
            step_results.append(
                {
                    "id": sid,
                    "ok": True,
                    "exit_code": 0,
                    "output": "validated",
                    "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
                }
            )
            continue

        if dry_run or kind == "noop":
            output = "dry_run" if dry_run else str(step.get("payload", "ok"))
            step_results.append(
                {
                    "id": sid,
                    "ok": True,
                    "exit_code": 0,
                    "output": output,
                    "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
                }
            )
            continue

        if kind == "echo":
            step_results.append(
                {
                    "id": sid,
                    "ok": True,
                    "exit_code": 0,
                    "output": str(step.get("payload") or step.get("command") or ""),
                    "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
                }
            )
            continue

        if kind == "command":
            cmd = str(step.get("command", "")).strip()
            if not cmd:
                overall_ok = False
                if not first_error:
                    first_error = f"Step '{sid}' has kind='command' with empty command."
                    first_error_code = "EMPTY_COMMAND"
                step_results.append(
                    {
                        "id": sid,
                        "ok": False,
                        "exit_code": 2,
                        "output": "",
                        "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
                    }
                )
                continue
            try:
                proc = subprocess.run(
                    cmd,
                    shell=True,
                    capture_output=True,
                    text=True,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                step_ok = proc.returncode == 0
                if not step_ok and overall_ok:
                    overall_ok = False
                    first_error = f"Step '{sid}' exited with code {proc.returncode}."
                    first_error_code = "STEP_FAILED"
                step_results.append(
                    {
                        "id": sid,
                        "ok": step_ok,
                        "exit_code": proc.returncode,
                        "output": (proc.stdout or proc.stderr or "").strip(),
                        "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
                    }
                )
            except OSError as exc:
                overall_ok = False
                if not first_error:
                    first_error = f"Step '{sid}' failed to spawn: {exc}"
                    first_error_code = "SPAWN_ERROR"
                step_results.append(
                    {
                        "id": sid,
                        "ok": False,
                        "exit_code": 1,
                        "output": str(exc),
                        "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
                    }
                )
            continue

        overall_ok = False
        if not first_error:
            first_error = f"Step '{sid}' has unsupported kind '{kind}'."
            first_error_code = "UNSUPPORTED_STEP_KIND"
        step_results.append(
            {
                "id": sid,
                "ok": False,
                "exit_code": 2,
                "output": f"unsupported kind: {kind}",
                "elapsed_us": (time.perf_counter_ns() - st0) // 1000,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": overall_ok,
        "backend": "python_fallback",
        "fallback_reason": fallback_reason,
        "workflow_id": workflow_id,
        "execution_order": execution_order,
        "waves": waves,
        "steps": step_results,
        "elapsed_us": (time.perf_counter_ns() - t0) // 1000,
        "error": first_error,
        "error_code": first_error_code,
        "os_headroom": headroom,
    }


def _invoke_native_binary(
    binary: Path,
    args: list[str],
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Invoke the compiled Blood binary with JSON on stdin and validate stdout JSON."""
    cmd = [str(binary), *args]
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError as exc:
        return None, f"Failed to execute native binary '{binary}': {exc}"

    stdout = (proc.stdout or "").strip()
    if not stdout:
        stderr = (proc.stderr or "").strip()
        return None, (
            f"Native binary exited with code {proc.returncode} and empty stdout"
            + (f": {stderr}" if stderr else ".")
        )

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return None, f"Native binary returned invalid JSON: {exc}"

    if not isinstance(parsed, dict):
        return None, "Native binary JSON output is not an object."

    required_keys = (
        _REQUIRED_BENCH_KEYS if (args and args[0] == "bench") else _REQUIRED_RESULT_KEYS
    )
    missing = required_keys - set(parsed.keys())
    if missing:
        return None, f"Native binary JSON missing required keys: {sorted(missing)}"

    parsed["backend"] = "blood_native"
    parsed.setdefault("fallback_reason", "")
    parsed.setdefault("error", "")
    parsed.setdefault("error_code", "")
    parsed.setdefault(
        "os_headroom",
        compute_os_headroom_parallelism(step_count=len(payload.get("steps", []))),
    )
    return parsed, ""


def _resolve_candidate_with_reason(
    binary_path: Path | str | None,
    *,
    repo_root: Path | str | None = None,
) -> tuple[Path | None, str]:
    if binary_path is not None:
        candidate = Path(binary_path).expanduser()
        if candidate.is_file():
            return candidate.resolve(), "explicit"
        return None, "native_binary_not_found"
    return resolve_smartscript_runner_binary_with_reason(repo_root=repo_root)


def validate_smartscript_dag(
    dag: dict[str, Any],
    *,
    force_python: bool = False,
    binary_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a SmartScript DAG using the native Blood binary or Python fallback."""
    payload = _normalize_dag_payload(dag, dry_run=True, iterations=1)
    if force_python:
        return _python_execute_dag(
            payload,
            mode="validate",
            fallback_reason="force_python_requested",
        )

    binary, resolve_reason = _resolve_candidate_with_reason(binary_path, repo_root=repo_root)
    if binary is None:
        return _python_execute_dag(
            payload,
            mode="validate",
            fallback_reason=resolve_reason,
        )

    native_result, reason = _invoke_native_binary(binary, ["validate"], payload)
    if native_result is not None:
        return native_result
    return _python_execute_dag(payload, mode="validate", fallback_reason=reason)


def run_smartscript_dag(
    dag: dict[str, Any],
    *,
    dry_run: bool = False,
    force_python: bool = False,
    binary_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a SmartScript DAG using the native Blood binary or Python fallback."""
    payload = _normalize_dag_payload(dag, dry_run=dry_run, iterations=1)
    if force_python:
        return _python_execute_dag(
            payload,
            mode="run",
            fallback_reason="force_python_requested",
        )

    binary, resolve_reason = _resolve_candidate_with_reason(binary_path, repo_root=repo_root)
    if binary is None:
        return _python_execute_dag(
            payload,
            mode="run",
            fallback_reason=resolve_reason,
        )

    cli_args = ["run"]
    if dry_run:
        cli_args.append("--dry-run")
    native_result, reason = _invoke_native_binary(binary, cli_args, payload)
    if native_result is not None:
        return native_result
    return _python_execute_dag(payload, mode="run", fallback_reason=reason)


def benchmark_native_vs_python(
    dag: dict[str, Any] | None = None,
    *,
    iterations: int = 100,
    step_count: int = 4,
    force_python: bool = False,
    binary_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Benchmark native Blood runner vs deterministic pure-Python runner."""
    iters = iterations if iterations > 0 else 1
    source_dag = dag if dag is not None else build_sample_dag(step_count=step_count)
    payload = _normalize_dag_payload(source_dag, dry_run=True, iterations=iters)
    headroom = compute_os_headroom_parallelism(step_count=len(payload["steps"]))

    py_t0 = time.perf_counter_ns()
    py_last: dict[str, Any] = {}
    for _ in range(iters):
        py_last = _python_execute_dag(
            payload,
            mode="run",
            fallback_reason="benchmark_python_baseline",
        )
    py_total_us = max(1, (time.perf_counter_ns() - py_t0) // 1000)
    py_avg_us = py_total_us / iters
    python_report = {
        "ok": bool(py_last.get("ok", False)),
        "iterations": iters,
        "total_us": py_total_us,
        "avg_us": round(py_avg_us, 3),
        "execution_order": py_last.get("execution_order", []),
        "waves": py_last.get("waves", []),
    }

    native_result: dict[str, Any] | None = None
    fallback_reason = ""
    if force_python:
        fallback_reason = "force_python_requested"
    else:
        binary, resolve_reason = _resolve_candidate_with_reason(
            binary_path, repo_root=repo_root
        )
        if binary is None:
            fallback_reason = resolve_reason
        else:
            native_result, fallback_reason = _invoke_native_binary(
                binary,
                ["bench", "--iterations", str(iters)],
                payload,
            )

    if native_result is not None:
        native_total_us = max(
            1, int(native_result.get("total_us", native_result.get("elapsed_us", 1)))
        )
        native_avg_us = native_total_us / iters
        native_order = native_result.get("execution_order")
        order_matches = (
            native_order == py_last.get("execution_order", [])
            if isinstance(native_order, list)
            else True
        )
        parity_ok = order_matches and bool(native_result.get("ok", False)) == bool(
            py_last.get("ok", False)
        )
        speedup = round(py_total_us / native_total_us, 3)
        sub_ms = bool(native_result.get("sub_millisecond", native_avg_us < 1000.0))
        backend = "blood_native"
        native_report = {
            "ok": bool(native_result.get("ok", False)),
            "backend": "blood_native",
            "iterations": int(native_result.get("iterations", iters)),
            "total_us": native_total_us,
            "avg_us": round(native_avg_us, 3),
            "median_us": native_result.get("median_us", round(native_avg_us, 3)),
            "p95_us": native_result.get("p95_us", round(native_avg_us, 3)),
            "sub_millisecond": sub_ms,
        }
    else:
        parity_ok = True
        speedup = 1.0
        sub_ms = False
        backend = "python_fallback"
        native_report = {
            "ok": False,
            "iterations": 0,
            "total_us": 0,
            "avg_us": 0.0,
            "execution_order": [],
            "waves": [],
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": bool(python_report["ok"])
        and (backend == "python_fallback" or (bool(native_report["ok"]) and parity_ok)),
        "backend": backend,
        "fallback_reason": fallback_reason,
        "workflow_id": payload["workflow_id"],
        "iterations": iters,
        "native": native_report,
        "python": python_report,
        "speedup_ratio": speedup,
        "parity_ok": parity_ok,
        "sub_millisecond_native": sub_ms,
        "os_headroom": headroom,
    }
