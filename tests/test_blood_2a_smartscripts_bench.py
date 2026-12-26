"""Blood 2A SmartScripts live head-to-head latency and RSS benchmark suite."""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SMARTSCRIPTS_DIR = REPO_ROOT / "fractalpus-native" / "smartscripts"
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

IN_PROCESS_ITERS = 200
COLD_STARTUP_TRIALS = 5
MAX_MEDIAN_US = 1000.0


@dataclass(frozen=True)
class BuiltCli:
    blood_bin: Path
    exe_path: Path
    db_path: Path


@dataclass(frozen=True)
class TimingAndRss:
    median_ms: float
    p95_ms: float
    peak_rss_mb: float
    rss_source: str


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for candidate in ("blood.exe", "blood"):
        tc_bin = TOOLCHAIN_DIR / candidate
        if tc_bin.is_file():
            return tc_bin
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _write_bench_manifest(path: Path) -> Path:
    manifest = {
        "skill_id": "ci-unblock",
        "workflow_name": "Fleet CI Unblock",
        "enabled": True,
        "degraded": False,
        "consecutive_failures": 0,
        "deopt_policy": {
            "degrade_after": 1,
            "max_consecutive_failures": 3,
            "rollback_to_previous": True,
        },
        "input_schema": [
            {"name": "repo_root", "param_type": "str", "required": True},
            {"name": "run_id", "param_type": "str", "required": False, "default": ""},
            {"name": "dry_run", "param_type": "bool", "required": False, "default": "false"},
        ],
        "preconditions": [
            {
                "name": "repo_root_non_empty",
                "field_path": "inputs.repo_root",
                "operator": "non_empty",
            }
        ],
        "steps": [
            {
                "step_index": 0,
                "action": "fleet.ci_unblock.inspect",
                "step_kind": "command",
                "modality": "cli",
                "expected_exit_code": 0,
                "optional": False,
                "avg_tokens_used": 320,
                "params": {"command": "echo", "args": "{{repo_root}} {{run_id}}"},
            }
        ],
        "postconditions": [
            {
                "name": "exit_zero",
                "field_path": "outputs.exit_code",
                "operator": "equals",
                "expected": "0",
            }
        ],
    }
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return path


def _prepare_python_store(store_dir: Path) -> Path:
    """Create a minimal valid Python SmartScriptStore skill matching the bench manifest."""
    from fractalpus.smartscripts._primitives import SkillCondition
    from fractalpus.smartscripts.compiler import (
        InputParamSpec,
        SmartScriptManifest,
        SmartScriptStep,
        _write_version_artifacts,
        generate_script_source,
    )

    manifest = SmartScriptManifest(
        skill_id="ci-unblock",
        workflow_name="Fleet CI Unblock",
        version=1,
        provenance="live_execution",
        verified_run_count=1,
        input_schema=[
            InputParamSpec(name="repo_root", param_type="str", required=True),
            InputParamSpec(name="run_id", param_type="str", required=False, default=""),
            InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
        ],
        preconditions=[
            SkillCondition(
                name="repo_root_non_empty",
                field_path="inputs.repo_root",
                operator="non_empty",
            )
        ],
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="fleet.ci_unblock.inspect",
                params={"argv": ["echo", "{{repo_root}}", "{{run_id}}"]},
                expected_exit_code=0,
                avg_tokens_used=320,
            )
        ],
        postconditions=[
            SkillCondition(
                name="exit_zero",
                field_path="outputs.exit_code",
                operator="equals",
                expected=0,
            )
        ],
        compiled_at_utc="2026-01-01T00:00:00Z",
        script_filename="v1_script.py",
    )
    source = generate_script_source(manifest)
    _write_version_artifacts(store_dir, manifest, source)
    return store_dir


def _run_and_measure_rss_psutil(
    cmd: list[str], psutil_mod: Any, cwd: Path | None = None
) -> tuple[float, float, str]:
    """Run subprocess and sample RSS via psutil."""
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    peak_rss_bytes = 0
    ps_proc = psutil_mod.Process(proc.pid)
    while proc.poll() is None:
        try:
            rss = ps_proc.memory_info().rss
            if rss > peak_rss_bytes:
                peak_rss_bytes = rss
        except (psutil_mod.NoSuchProcess, psutil_mod.AccessDenied):
            break
        time.sleep(0.002)
    stdout, stderr = proc.communicate(timeout=60)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, (
        f"Benchmark subprocess failed (rc={proc.returncode}): {cmd}\n"
        f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    return elapsed_ms, peak_rss_bytes / (1024.0 * 1024.0), "psutil"


def _run_and_measure_rss_win32_psapi(
    cmd: list[str], cwd: Path | None = None
) -> tuple[float, float, str]:
    """Windows fallback via a private WinDLL('psapi') GetProcessMemoryInfo call."""
    import ctypes
    from ctypes import wintypes

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    # Use a fresh WinDLL instance with c_void_p argtypes so we never collide
    # with another module's global ctypes.windll.psapi.GetProcessMemoryInfo.argtypes.
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    get_process_memory_info = psapi.GetProcessMemoryInfo
    get_process_memory_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    get_process_memory_info.restype = wintypes.BOOL

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    counters = _ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
    handle = int(proc._handle)  # type: ignore[attr-defined]
    stdout, stderr = proc.communicate(timeout=60)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    peak_rss_mb = 0.0
    if get_process_memory_info(ctypes.c_void_p(handle), ctypes.byref(counters), counters.cb):
        peak_rss_mb = counters.PeakWorkingSetSize / (1024.0 * 1024.0)
    assert proc.returncode == 0, (
        f"Benchmark subprocess failed (rc={proc.returncode}): {cmd}\n"
        f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    return elapsed_ms, peak_rss_mb, "win32_psapi"


def _run_and_measure_rss(cmd: list[str], cwd: Path | None = None) -> tuple[float, float, str]:
    """Run subprocess, returning (elapsed_ms, peak_rss_mb, rss_source)."""
    psutil_mod: Any = None
    try:
        import psutil  # type: ignore[import-not-found]

        psutil_mod = psutil
    except ImportError:
        psutil_mod = None

    if psutil_mod is not None:
        return _run_and_measure_rss_psutil(cmd, psutil_mod, cwd=cwd)

    if os.name == "nt":
        return _run_and_measure_rss_win32_psapi(cmd, cwd=cwd)

    import resource

    t0 = time.perf_counter()
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=60,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res.returncode == 0, (
        f"Benchmark subprocess failed (rc={res.returncode}): {cmd}\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    ru_maxrss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    peak_rss_mb = ru_maxrss / (1024.0 * 1024.0) if sys.platform == "darwin" else ru_maxrss / 1024.0
    return elapsed_ms, peak_rss_mb, "rusage_children"


def _measure_trials(cmd: list[str], trials: int, cwd: Path | None = None) -> TimingAndRss:
    timings_ms: list[float] = []
    peak_rss_mb = 0.0
    rss_source = "unknown"
    for _ in range(trials):
        elapsed_ms, rss_mb, rss_source = _run_and_measure_rss(cmd, cwd=cwd)
        timings_ms.append(elapsed_ms)
        if rss_mb > peak_rss_mb:
            peak_rss_mb = rss_mb
    return TimingAndRss(
        median_ms=statistics.median(timings_ms),
        p95_ms=_percentile(timings_ms, 95.0),
        peak_rss_mb=peak_rss_mb,
        rss_source=rss_source,
    )


@pytest.fixture(scope="module")
def built_cli(tmp_path_factory: pytest.TempPathFactory) -> BuiltCli:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    build_dir = tmp_path_factory.mktemp("blood_2a_smartscripts_bench_build")
    tmp_db = build_dir / "smartscripts_bench.db"
    exe_name = "fractalpus-smartscripts.exe" if os.name == "nt" else "fractalpus-smartscripts"
    exe_path = build_dir / exe_name

    try:
        build_res = subprocess.run(
            [
                str(blood_bin),
                "build",
                "--release",
                "--db",
                str(tmp_db),
                "-o",
                str(exe_path),
            ],
            cwd=str(SMARTSCRIPTS_DIR),
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert build_res.returncode == 0, (
            f"blood build --release failed (rc={build_res.returncode}):\n"
            f"STDOUT:\n{build_res.stdout}\nSTDERR:\n{build_res.stderr}"
        )
        assert exe_path.is_file(), f"Expected built binary at {exe_path}"
        yield BuiltCli(blood_bin=blood_bin, exe_path=exe_path, db_path=tmp_db)
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(SMARTSCRIPTS_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def test_bench_in_process_latency_under_1ms(built_cli: BuiltCli, tmp_path: Path) -> None:
    manifest_path = _write_bench_manifest(tmp_path / "bench.manifest.json")

    res = subprocess.run(
        [
            str(built_cli.exe_path),
            "bench",
            "--manifest",
            str(manifest_path),
            "--input",
            "repo_root=.",
            "--input",
            "run_id=51884702668",
            "--iters",
            str(IN_PROCESS_ITERS),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, (
        f"bench failed (rc={res.returncode}):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    data = json.loads(res.stdout.strip())
    for key in ("iters", "median_us", "p95_us", "mean_us", "total_us"):
        assert key in data, f"Missing {key!r} in bench output: {data}"

    median_us = float(data["median_us"])
    print(
        f"\n[BLOOD 2A BENCH] in-process ({data['iters']} iters): "
        f"median={median_us:.2f} us | p95={float(data['p95_us']):.2f} us | "
        f"mean={float(data['mean_us']):.2f} us | total={float(data['total_us']):.2f} us"
    )
    assert median_us < MAX_MEDIAN_US, (
        f"Expected in-process median_us < {MAX_MEDIAN_US}, got {median_us:.2f} us: {data}"
    )


def test_bench_head_to_head_cold_startup_and_rss(built_cli: BuiltCli, tmp_path: Path) -> None:
    manifest_path = _write_bench_manifest(tmp_path / "bench.manifest.json")
    py_store_dir = _prepare_python_store(tmp_path / "py_store")

    blood_cmd = [
        str(built_cli.exe_path),
        "run",
        "--manifest",
        str(manifest_path),
        "--input",
        "repo_root=.",
        "--input",
        "run_id=51884702668",
        "--dry-run",
    ]
    py_snippet = (
        "from fractalpus.smartscripts.runtime import SmartScriptRuntime; "
        f"rt = SmartScriptRuntime(store_dir={str(py_store_dir)!r}); "
        "r = rt.run('ci-unblock', {'repo_root': '.', 'run_id': '51884702668', 'dry_run': True}, dry_run=True); "
        "assert r.success, r.to_dict()"
    )
    py_cmd = [sys.executable, "-c", py_snippet]

    blood_stats = _measure_trials(blood_cmd, trials=COLD_STARTUP_TRIALS)
    py_stats = _measure_trials(py_cmd, trials=COLD_STARTUP_TRIALS, cwd=REPO_ROOT)

    speedup = py_stats.median_ms / blood_stats.median_ms if blood_stats.median_ms > 0 else 0.0
    rss_ratio = py_stats.peak_rss_mb / blood_stats.peak_rss_mb if blood_stats.peak_rss_mb > 0 else 0.0

    print(
        f"\n[BLOOD 2A HEAD-TO-HEAD] cold startup ({COLD_STARTUP_TRIALS} trials):\n"
        f"  Blood native : median={blood_stats.median_ms:.2f} ms | p95={blood_stats.p95_ms:.2f} ms | "
        f"peak_rss={blood_stats.peak_rss_mb:.2f} MB ({blood_stats.rss_source})\n"
        f"  Python runtime: median={py_stats.median_ms:.2f} ms | p95={py_stats.p95_ms:.2f} ms | "
        f"peak_rss={py_stats.peak_rss_mb:.2f} MB ({py_stats.rss_source})\n"
        f"  Speedup       : {speedup:.2f}x faster cold startup\n"
        f"  RSS ratio     : {rss_ratio:.2f}x lower peak RSS"
    )

    assert blood_stats.median_ms > 0.0
    assert py_stats.median_ms > 0.0


def test_measure_rss_psutil_path() -> None:
    """Verify the psutil RSS measurement path directly when psutil is installed."""
    psutil_mod = pytest.importorskip("psutil")
    elapsed_ms, peak_rss_mb, rss_source = _run_and_measure_rss_psutil(
        [sys.executable, "-c", "import time; time.sleep(0.02)"],
        psutil_mod,
    )
    assert elapsed_ms > 0.0
    assert peak_rss_mb > 0.0
    assert rss_source == "psutil"


def test_measure_rss_win32_psapi_fallback() -> None:
    """Verify the Win32 ctypes psapi fallback directly, even with polluted global windll argtypes."""
    if os.name != "nt":
        pytest.skip("Windows-only Win32 psapi ctypes fallback")

    import ctypes
    from ctypes import wintypes

    class _ForeignProcessMemoryCounters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD)]

    global_fn = ctypes.windll.psapi.GetProcessMemoryInfo
    prev_argtypes = global_fn.argtypes
    prev_restype = global_fn.restype
    try:
        # Simulate another module/test mutating global ctypes.windll.psapi.GetProcessMemoryInfo.
        global_fn.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ForeignProcessMemoryCounters),
            wintypes.DWORD,
        ]
        elapsed_ms, peak_rss_mb, rss_source = _run_and_measure_rss_win32_psapi(
            [sys.executable, "-c", "print('win32_psapi_ok')"]
        )
    finally:
        global_fn.argtypes = prev_argtypes
        global_fn.restype = prev_restype

    assert elapsed_ms > 0.0
    assert peak_rss_mb > 0.0
    assert rss_source == "win32_psapi"
