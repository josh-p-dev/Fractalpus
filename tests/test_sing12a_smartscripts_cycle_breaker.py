"""SING-12A (#9778): Break SmartScripts `_ModuleLock` 2-cycles.

Verifies:
1. AST import-graph has zero top-level mutual import edges between:
   - ``fractalpus.smartscripts.healer`` <-> ``fractalpus.smartscripts.runtime``
   - ``fractalpus.smartscripts.breaker_half_open_probe`` <-> ``fractalpus.smartscripts.breakers``
2. 8-thread concurrent cold-import stress test completes in <2s with 0 deadlocks/ImportErrors
   (plus fresh-subprocess verification).
3. Full public API parity and real runtime behavior across both pairs.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

_MODULE_FILES: dict[str, Path] = {
    "fractalpus.smartscripts.healer": _REPO_ROOT / "fractalpus" / "smartscripts" / "healer.py",
    "fractalpus.smartscripts.runtime": _REPO_ROOT / "fractalpus" / "smartscripts" / "runtime.py",
    "fractalpus.smartscripts.breaker_half_open_probe": (
        _REPO_ROOT / "fractalpus" / "smartscripts" / "breaker_half_open_probe.py"
    ),
    "fractalpus.smartscripts.breakers": _REPO_ROOT / "fractalpus" / "smartscripts" / "breakers.py",
}

_FORBIDDEN_DIRECT_PAIRS: tuple[tuple[str, str], ...] = (
    ("fractalpus.smartscripts.healer", "fractalpus.smartscripts.runtime"),
    ("fractalpus.smartscripts.breaker_half_open_probe", "fractalpus.smartscripts.breakers"),
)


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id == "typing"
    )


def _collect_top_level_imports(path: Path, current_module: str) -> set[str]:
    """Return module targets imported at module top level, ignoring TYPE_CHECKING and defs."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = current_module.rsplit(".", 1)[0]
    targets: set[str] = set()

    def _visit_stmt(stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(stmt, ast.If):
            if not _is_type_checking_guard(stmt.test):
                for child in stmt.body:
                    _visit_stmt(child)
            for child in stmt.orelse:
                _visit_stmt(child)
            return
        if isinstance(stmt, (ast.Try, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
            for attr in ("body", "orelse", "finalbody"):
                for child in getattr(stmt, attr, ()):
                    _visit_stmt(child)
            for handler in getattr(stmt, "handlers", ()):
                for child in handler.body:
                    _visit_stmt(child)
            return
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                targets.add(alias.name)
            return
        if isinstance(stmt, ast.ImportFrom):
            base = stmt.module or ""
            if stmt.level > 0:
                parts = package.split(".")
                if stmt.level > 1:
                    parts = parts[: -(stmt.level - 1)]
                prefix = ".".join(parts)
                full_base = f"{prefix}.{base}" if base else prefix
            else:
                full_base = base
            if full_base:
                targets.add(full_base)
            for alias in stmt.names:
                if alias.name != "*" and full_base:
                    targets.add(f"{full_base}.{alias.name}")

    for node in tree.body:
        _visit_stmt(node)
    return targets


def test_ast_no_top_level_mutual_imports() -> None:
    graph: dict[str, set[str]] = {
        mod_name: _collect_top_level_imports(path, mod_name)
        for mod_name, path in _MODULE_FILES.items()
    }

    for left, right in _FORBIDDEN_DIRECT_PAIRS:
        assert right not in graph[left], f"Unexpected top-level import: {left} -> {right}"
        assert left not in graph[right], f"Unexpected top-level import: {right} -> {left}"


def test_8_thread_concurrent_cold_import_eviction() -> None:
    targets = list(_MODULE_FILES.keys())
    # Warm transitive dependencies once, then evict all 4 target modules.
    for mod_name in targets:
        importlib.import_module(mod_name)
    for mod_name in targets:
        sys.modules.pop(mod_name, None)

    worker_count = 8
    barrier = threading.Barrier(worker_count)
    errors: list[tuple[int, str, str]] = []
    error_lock = threading.Lock()

    def _worker(idx: int) -> None:
        mod_name = targets[idx % len(targets)]
        try:
            barrier.wait(timeout=5.0)
            mod = importlib.import_module(mod_name)
            if mod is None:
                raise ImportError(f"Imported None for {mod_name}")
        except BaseException as exc:  # noqa: BLE001 - surface any failure from worker thread
            with error_lock:
                errors.append((idx, mod_name, repr(exc)))

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(worker_count)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    elapsed_s = time.perf_counter() - t0

    still_alive = [i for i, t in enumerate(threads) if t.is_alive()]
    assert not still_alive, f"Threads deadlocked during concurrent import: {still_alive}"
    assert not errors, f"Concurrent import errors: {errors}"
    assert elapsed_s < 2.0, f"8-thread cold import took {elapsed_s:.3f}s (expected <2.0s)"


def test_8_thread_concurrent_import_fresh_subprocess() -> None:
    script = (
        "import importlib, threading, time\n"
        "mods = [\n"
        "    'fractalpus.smartscripts.healer',\n"
        "    'fractalpus.smartscripts.runtime',\n"
        "    'fractalpus.smartscripts.breaker_half_open_probe',\n"
        "    'fractalpus.smartscripts.breakers',\n"
        "]\n"
        "barrier = threading.Barrier(8)\n"
        "errors = []\n"
        "def run(i):\n"
        "    try:\n"
        "        barrier.wait(timeout=10.0)\n"
        "        importlib.import_module(mods[i % len(mods)])\n"
        "    except BaseException as exc:\n"
        "        errors.append((i, repr(exc)))\n"
        "threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]\n"
        "for t in threads: t.start()\n"
        "for t in threads: t.join(timeout=20.0)\n"
        "assert not any(t.is_alive() for t in threads), 'deadlock detected'\n"
        "assert not errors, f'errors={errors}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_breakers_and_half_open_probe_api_parity(tmp_path: Path) -> None:
    from fractalpus.smartscripts import breaker_half_open_probe, breakers

    assert "HalfOpenProbeReceipt" in breakers.__all__
    assert "probe_breaker_half_open_recovery" in breakers.__all__
    assert breakers.HalfOpenProbeReceipt is breaker_half_open_probe.HalfOpenProbeReceipt
    assert (
        breakers.probe_breaker_half_open_recovery
        is breaker_half_open_probe.probe_breaker_half_open_recovery
    )

    with pytest.raises(AttributeError):
        _ = breakers.nonexistent_sing12a_symbol  # type: ignore[attr-defined]

    policy = breakers.CircuitBreakerPolicy(
        failure_threshold=1,
        cooldown_s=30.0,
        half_open_success_threshold=1,
        demotion_open_cycles=5,
    )
    breaker = breakers.SmartScriptCircuitBreaker("sing12a-parity", policy=policy)
    breaker.record_failure("transient_timeout", now_s=100.0)
    assert breaker.state == "open"

    state_file = tmp_path / "breaker_state.json"
    early = breakers.probe_breaker_half_open_recovery(
        breaker,
        lambda: True,
        now_s=110.0,
        state_path=state_file,
    )
    assert isinstance(early, breakers.HalfOpenProbeReceipt)
    assert early.probe_executed is False
    assert early.error == "cooldown_not_elapsed"

    failed_probe = breaker.probe_half_open_recovery(
        lambda: False,
        now_s=131.0,
        backoff_factor=2.0,
        state_path=state_file,
    )
    assert failed_probe.probe_executed is True
    assert failed_probe.recovered is False
    assert failed_probe.state == "open"
    assert failed_probe.next_cooldown_seconds == 60.0

    recovered = breaker.probe_half_open_recovery(
        lambda: True,
        now_s=192.0,
        state_path=state_file,
    )
    assert recovered.probe_executed is True
    assert recovered.recovered is True
    assert recovered.state == "closed"
    assert breaker.state == "closed"


def test_healer_and_runtime_api_parity(tmp_path: Path) -> None:
    from fractalpus.smartscripts import healer, runtime
    from fractalpus.smartscripts.compiler import SmartScriptStep

    assert "SelfHealingEngine" in healer.__all__
    assert "propose_deterministic_repair" in healer.__all__
    assert "SmartScriptRuntime" in runtime.__all__

    engine = healer.SelfHealingEngine()
    rt = runtime.SmartScriptRuntime(store_dir=tmp_path / "smartscripts", healer=engine)
    assert rt.healer is engine

    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="shell",
        action="run_cmd",
        params={"argv": [sys.executable, "-c", "print('ok')"]},
        timeout_s=10.0,
        retry_max=0,
    )
    ctx = healer.StepFailureContext(
        skill_id="sing12a-healer-parity",
        version=1,
        failed_step_index=0,
        failed_step=step,
        resolved_params={},
        inputs={},
        prior_step_outputs=[],
        exit_code=124,
        stderr="command timed out",
    )
    proposal = healer.propose_deterministic_repair(ctx)
    assert isinstance(proposal, healer.RepairProposal)
    assert proposal.patched_step.timeout_s > step.timeout_s
    assert proposal.patched_step.retry_max > step.retry_max
