"""Zero-dependency Native vs Python Pareto Dominance Oracle.

Evaluates a native candidate executable against its Python baseline using:
1. ``PairedSubprocessHarness``: fresh isolated OS subprocesses, interleaved A/B
   execution, per-trial isolated workdirs, and zero-dependency cross-platform
   peak RSS measurement (Win32 Job Object / ``GetProcessMemoryInfo``, POSIX
   ``os.wait4``).
2. ``NativeParetoOracle``: fail-closed parity invariant (unconditional veto),
   anytime-valid ``MultiMetricEValueGateV2`` scoring, and strict Pareto
   dominance + threshold checks.
3. Cryptographic attestation via ``EvalReceiptCapsule`` and fail-closed
   ``SignedParetoLeaderboard`` recording.
"""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import functools
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from fractalpus.arena_v2.evalue_gate_v2 import (
    AxisSpec,
    AxisVerdict,
    ConfidenceSequenceState,
    GateDecision,
    GateVerdictReceipt,
    MultiMetricEValueGateV2,
)
from fractalpus.arena_v2.signed_leaderboard import (
    ReleaseMetrics,
    SignedLeaderboardEntry,
    SignedParetoLeaderboard,
)
from fractalpus.proof_carrying_capsules import (
    EvalReceiptCapsule,
    EvaluatorManifest,
    ReceiptReplayGuard,
    attest_eval_receipt,
    verify_eval_receipt_capsule,
)

if TYPE_CHECKING:
    from fractalpus.arena.native_adapters import (
        GateThresholds,
        NativeSubsystemSpec,
        ParityVector,
    )

SCHEMA_VERSION = "1.0"
EVALUATOR_ID = "fractalpus.arena.native_pareto_oracle"
RECEIPT_KIND = "native_pareto_retirement"
_EPS = 1e-9
_BYTES_PER_MIB = 1024.0 * 1024.0
_KIB_PER_MIB = 1024.0
_JOB_EXTENDED_LIMIT_INFO_CLASS = 9
_GNU_TIME_RSS_PREFIX = "FRACTALPUS_MAXRSS_KIB="
_LINUX_WAIT4_TRAMPOLINE = (
    "import json,os,subprocess,sys,time\n"
    "mp=sys.argv[1];cmd=sys.argv[3:]\n"
    "t0=time.perf_counter_ns()\n"
    "p=subprocess.Popen(cmd)\n"
    "_,st,ru=os.wait4(p.pid,0)\n"
    "ms=(time.perf_counter_ns()-t0)/1_000_000.0\n"
    "rc=os.waitstatus_to_exitcode(st)\n"
    "p.returncode=rc\n"
    "with open(mp,'w',encoding='utf-8') as fh:\n"
    " json.dump({'wall_ms':ms,'maxrss_kib':int(ru.ru_maxrss)},fh)\n"
    "raise SystemExit(rc if rc>=0 else 128+abs(rc))\n"
)

__all__ = (
    "EVALUATOR_ID",
    "EvalConfig",
    "NativeParetoOracle",
    "NativeParetoVerdict",
    "PairedSample",
    "PairedSubprocessHarness",
    "ParitySummary",
    "RECEIPT_KIND",
    "RuntimeProfile",
    "SCHEMA_VERSION",
    "SubprocessResult",
    "attest_native_pareto_verdict",
    "build_native_oracle_manifest",
    "main",
    "record_on_leaderboard",
    "to_leaderboard_metrics",
    "verify_native_pareto_verdict",
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _source_code_digest() -> str:
    try:
        raw = Path(__file__).read_bytes()
    except OSError:
        raw = EVALUATOR_ID.encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _resolve_default_release_tag() -> str:
    try:
        import fractalpus

        ver = getattr(fractalpus, "__version__", "")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except Exception:
        pass
    return "unreleased"


# ---------------------------------------------------------------------------
# Win32 ctypes structures for zero-dependency peak RSS measurement
# ---------------------------------------------------------------------------

if sys.platform == "win32":

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _JobObjectBasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JobObjectExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobObjectBasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def _win32_create_job() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        handle = kernel32.CreateJobObjectW(None, None)
        return int(handle) if handle else None
    except Exception:
        return None


def _win32_assign_job(job_handle: int, proc_handle: int) -> bool:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.AssignProcessToJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        return bool(kernel32.AssignProcessToJobObject(job_handle, proc_handle))
    except Exception:
        return False


def _win32_query_job_peak_mb(job_handle: int) -> float | None:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.QueryInformationJobObject.restype = ctypes.c_int
        info = _JobObjectExtendedLimitInfo()
        ret_len = ctypes.c_uint32(0)
        ok = kernel32.QueryInformationJobObject(
            job_handle,
            _JOB_EXTENDED_LIMIT_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(ret_len),
        )
        if not ok:
            return None
        peak = int(info.PeakJobMemoryUsed) or int(info.PeakProcessMemoryUsed)
        return (peak / _BYTES_PER_MIB) if peak > 0 else None
    except Exception:
        return None


def _win32_query_proc_peak_mb(proc_handle: int) -> float | None:
    try:
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        pmc = _ProcessMemoryCounters()
        pmc.cb = ctypes.sizeof(pmc)
        ok = psapi.GetProcessMemoryInfo(
            proc_handle,
            ctypes.byref(pmc),
            pmc.cb,
        )
        if not ok:
            return None
        peak = int(pmc.PeakWorkingSetSize)
        return (peak / _BYTES_PER_MIB) if peak > 0 else None
    except Exception:
        return None


def _win32_close_handle(handle: int | None) -> None:
    if handle is None or sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle(handle)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubprocessResult:
    """Measured outcome of a single isolated subprocess invocation."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    wall_ms: float
    peak_ram_mb: float | None
    timed_out: bool = False


@dataclass(frozen=True)
class EvalConfig:
    """Configuration for a paired native-vs-Python evaluation run."""

    repo_root: Path
    candidate_exe: Path
    release_tag: str = "unreleased"
    commit_sha: str = "unknown"
    warmup_runs: int | None = None
    measured_runs: int | None = None
    limit: int | None = None


@dataclass(frozen=True)
class ParitySummary:
    """Aggregated parity check summary across all vectors and trials."""

    total: int
    passed: int
    failed: int
    parity_rate: float
    failed_vectors: tuple[dict[str, Any], ...] = ()

    @property
    def exact_match(self) -> bool:
        """Return True iff at least one vector ran and 100% matched."""
        return self.total > 0 and self.passed == self.total and self.failed == 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize parity summary to a JSON-compatible dictionary."""
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "parity_rate": round(self.parity_rate, 6),
            "failed_vectors": [dict(v) for v in self.failed_vectors],
        }


@dataclass(frozen=True)
class RuntimeProfile:
    """Pure-stdlib latency and peak-memory summary profile."""

    n: int
    p50_ms: float
    p95_ms: float
    mean_ms: float
    min_ms: float
    max_ms: float
    peak_ram_mb: float | None
    timeout_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize runtime latency and peak-RAM profile to a dictionary."""
        return {
            "n": self.n,
            "p50_ms": round(self.p50_ms, 6),
            "p95_ms": round(self.p95_ms, 6),
            "mean_ms": round(self.mean_ms, 6),
            "min_ms": round(self.min_ms, 6),
            "max_ms": round(self.max_ms, 6),
            "peak_ram_mb": (
                round(self.peak_ram_mb, 6)
                if self.peak_ram_mb is not None
                else None
            ),
            "timeout_count": self.timeout_count,
        }


@dataclass(frozen=True)
class PairedSample:
    """Single paired baseline-vs-candidate measurement on one vector."""

    vector_id: str
    trial_index: int
    order: str
    python_wall_ms: float
    native_wall_ms: float
    python_peak_ram_mb: float | None
    native_peak_ram_mb: float | None
    python_exit_code: int
    native_exit_code: int
    parity_ok: bool
    parity_error: str | None = None
    python_verdict: str = ""
    native_verdict: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize paired sample metrics and parity outcome to a dictionary."""
        return {
            "vector_id": self.vector_id,
            "trial_index": self.trial_index,
            "order": self.order,
            "python_wall_ms": round(self.python_wall_ms, 6),
            "native_wall_ms": round(self.native_wall_ms, 6),
            "python_peak_ram_mb": (
                round(self.python_peak_ram_mb, 6)
                if self.python_peak_ram_mb is not None
                else None
            ),
            "native_peak_ram_mb": (
                round(self.native_peak_ram_mb, 6)
                if self.native_peak_ram_mb is not None
                else None
            ),
            "python_exit_code": self.python_exit_code,
            "native_exit_code": self.native_exit_code,
            "parity_ok": self.parity_ok,
            "parity_error": self.parity_error,
            "python_verdict": self.python_verdict,
            "native_verdict": self.native_verdict,
        }


@dataclass(frozen=True)
class NativeParetoVerdict:
    """SHA-256-hashed fail-closed verdict for native candidate promotion."""

    schema_version: str
    subsystem: str
    release_tag: str
    commit_sha: str
    evaluated_utc: str
    verdict: str
    pareto_dominates: bool
    retirement_authorized: bool
    reasons: tuple[str, ...]
    parity: ParitySummary
    python_profile: RuntimeProfile
    native_profile: RuntimeProfile
    speedup_p50: float
    e_value: float
    e_value_threshold: float
    gate_decision: str
    gate_verdict_dict: dict[str, Any] = field(default_factory=dict)
    samples: tuple[PairedSample, ...] = ()
    receipt_sha256: str = ""
    proof_capsule: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            digest = _sha256_canonical(self.canonical_payload())
            object.__setattr__(self, "receipt_sha256", digest)

    @property
    def evalue_gate_verdict(self) -> dict[str, Any]:
        """Alias for ``gate_verdict_dict`` for contract compatibility."""
        return self.gate_verdict_dict

    def canonical_payload(self) -> dict[str, Any]:
        """Return canonical verdict fields covered by ``receipt_sha256``."""
        return {
            "schema_version": self.schema_version,
            "subsystem": self.subsystem,
            "release_tag": self.release_tag,
            "commit_sha": self.commit_sha,
            "evaluated_utc": self.evaluated_utc,
            "verdict": self.verdict,
            "pareto_dominates": self.pareto_dominates,
            "retirement_authorized": self.retirement_authorized,
            "reasons": list(self.reasons),
            "parity": self.parity.to_dict(),
            "python_profile": self.python_profile.to_dict(),
            "native_profile": self.native_profile.to_dict(),
            "speedup_p50": round(self.speedup_p50, 6),
            "e_value": round(self.e_value, 6),
            "e_value_threshold": round(self.e_value_threshold, 6),
            "gate_decision": self.gate_decision,
            "gate_verdict_dict": dict(self.gate_verdict_dict),
            "samples": [s.to_dict() for s in self.samples],
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict including ``receipt_sha256`` and optional capsule."""
        data = self.canonical_payload()
        data["receipt_sha256"] = self.receipt_sha256
        if self.proof_capsule is not None:
            data["proof_capsule"] = dict(self.proof_capsule)
        return data


# ---------------------------------------------------------------------------
# Zero-dependency paired subprocess harness
# ---------------------------------------------------------------------------


def _build_clean_env(env_overrides: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    env["FRACTALPUS_DISABLE_JEV"] = "1"
    if env_overrides:
        for key, val in env_overrides.items():
            env[str(key)] = str(val)
    return env


def _drain_stream(stream: Any, bucket: list[bytes]) -> None:
    if stream is None:
        return
    try:
        bucket.append(stream.read())
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _parse_gnu_time_maxrss_mb(text: str) -> float | None:
    """Parse ``FRACTALPUS_MAXRSS_KIB=<int>`` emitted by GNU ``time -o``."""
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(_GNU_TIME_RSS_PREFIX):
            continue
        raw = stripped[len(_GNU_TIME_RSS_PREFIX) :].strip()
        try:
            kib = float(raw)
        except ValueError:
            continue
        if math.isfinite(kib) and kib > 0.0:
            return kib / _KIB_PER_MIB
    return None


def _parse_trampoline_metrics(text: str) -> tuple[float | None, float | None]:
    """Parse JSON wall_ms and peak_ram_mb from the Linux wait4 trampoline."""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(payload, Mapping):
        return None, None
    wall_ms: float | None = None
    raw_wall = payload.get("wall_ms")
    if isinstance(raw_wall, (int, float)) and not isinstance(raw_wall, bool):
        val = float(raw_wall)
        if math.isfinite(val) and val >= 0.0:
            wall_ms = val
    peak_ram_mb: float | None = None
    raw_rss = payload.get("maxrss_kib")
    if isinstance(raw_rss, (int, float)) and not isinstance(raw_rss, bool):
        kib = float(raw_rss)
        if math.isfinite(kib) and kib > 0.0:
            peak_ram_mb = kib / _KIB_PER_MIB
    return wall_ms, peak_ram_mb


def _probe_gnu_time_exe(exe: str) -> bool:
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            probe_file = Path(tmp) / "probe_rss.txt"
            subprocess.run(
                [
                    exe,
                    "-o",
                    str(probe_file),
                    "-f",
                    f"{_GNU_TIME_RSS_PREFIX}%M",
                    "--",
                    sys.executable,
                    "-S",
                    "-B",
                    "-c",
                    "pass",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            if not probe_file.is_file():
                return False
            text = probe_file.read_text(encoding="utf-8", errors="replace")
            return _parse_gnu_time_maxrss_mb(text) is not None
    except Exception:
        return False


@functools.lru_cache(maxsize=1)
def _find_gnu_time() -> str | None:
    """Locate and probe GNU ``time`` supporting ``-o`` and ``-f %M`` on Linux."""
    if not sys.platform.startswith("linux"):
        return None
    candidates: list[str] = []
    which_time = shutil.which("time")
    if which_time:
        candidates.append(which_time)
    if "/usr/bin/time" not in candidates and os.path.isfile("/usr/bin/time"):
        candidates.append("/usr/bin/time")
    for exe in candidates:
        if _probe_gnu_time_exe(exe):
            return exe
    return None


def _kill_posix_proc(proc: subprocess.Popen[bytes], *, kill_pg: bool) -> None:
    if kill_pg and hasattr(os, "killpg") and hasattr(signal, "SIGKILL"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _wait_posix_rusage(
    proc: subprocess.Popen[bytes],
    timeout_s: float,
    *,
    kill_pg: bool = False,
) -> tuple[int, float | None, bool]:
    timed_out_ev = threading.Event()
    peak_ram_mb: float | None = None
    exit_code = -1

    def _on_timeout() -> None:
        timed_out_ev.set()
        _kill_posix_proc(proc, kill_pg=kill_pg)

    timer = threading.Timer(timeout_s, _on_timeout)
    timer.start()
    try:
        _, status, rusage = os.wait4(proc.pid, 0)
        timer.cancel()
        exit_code = os.waitstatus_to_exitcode(status)
        proc.returncode = exit_code
        maxrss = float(getattr(rusage, "ru_maxrss", 0))
        if maxrss > 0:
            divisor = _BYTES_PER_MIB if sys.platform == "darwin" else _KIB_PER_MIB
            peak_ram_mb = maxrss / divisor
    except Exception:
        timer.cancel()
        timed_out_ev.set()
    return exit_code, peak_ram_mb, timed_out_ev.is_set()


def _exec_posix_wait4(
    cmd: Sequence[str],
    *,
    cwd: Path,
    stdin_bytes: bytes,
    env: Mapping[str, str],
    timeout_s: float,
    start_new_session: bool = False,
) -> SubprocessResult:
    t0 = time.perf_counter_ns()
    proc = subprocess.Popen(
        list(cmd),
        cwd=str(cwd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        start_new_session=start_new_session,
    )
    out_buf: list[bytes] = []
    err_buf: list[bytes] = []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_buf))
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_buf))
    t_out.start()
    t_err.start()
    if proc.stdin is not None:
        try:
            if stdin_bytes:
                proc.stdin.write(stdin_bytes)
            proc.stdin.close()
        except OSError:
            pass
    exit_code, peak_ram_mb, timed_out = _wait_posix_rusage(
        proc, timeout_s, kill_pg=start_new_session
    )
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    if timed_out or exit_code == -9:
        timed_out = timed_out or (wall_ms >= timeout_s * 1000.0)
    return SubprocessResult(
        exit_code=exit_code,
        stdout=b"".join(out_buf),
        stderr=b"".join(err_buf),
        wall_ms=wall_ms,
        peak_ram_mb=peak_ram_mb,
        timed_out=timed_out,
    )


def _run_linux_isolated_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    stdin_bytes: bytes,
    env: Mapping[str, str],
    timeout_s: float,
) -> SubprocessResult:
    """Double-exec on Linux so child ru_maxrss does not inherit parent pytest RSS."""
    gnu_time = _find_gnu_time()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        metrics_file = Path(tmp) / "metrics.out"
        if gnu_time is not None:
            wrapped = [
                gnu_time,
                "-o",
                str(metrics_file),
                "-f",
                f"{_GNU_TIME_RSS_PREFIX}%M",
                "--",
                *cmd,
            ]
        else:
            wrapped = [
                sys.executable,
                "-S",
                "-B",
                "-c",
                _LINUX_WAIT4_TRAMPOLINE,
                str(metrics_file),
                "--",
                *cmd,
            ]
        res = _exec_posix_wait4(
            wrapped,
            cwd=cwd,
            stdin_bytes=stdin_bytes,
            env=env,
            timeout_s=timeout_s,
            start_new_session=True,
        )
        text = (
            metrics_file.read_text(encoding="utf-8", errors="replace")
            if metrics_file.is_file()
            else ""
        )
    if gnu_time is not None:
        parsed_ram = _parse_gnu_time_maxrss_mb(text)
        return replace(
            res,
            peak_ram_mb=parsed_ram if parsed_ram is not None else res.peak_ram_mb,
        )
    inner_wall, parsed_ram = _parse_trampoline_metrics(text)
    return replace(
        res,
        wall_ms=inner_wall if inner_wall is not None else res.wall_ms,
        peak_ram_mb=parsed_ram if parsed_ram is not None else res.peak_ram_mb,
    )


def _run_posix_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    stdin_bytes: bytes,
    env: Mapping[str, str],
    timeout_s: float,
) -> SubprocessResult:
    if sys.platform.startswith("linux"):
        return _run_linux_isolated_subprocess(
            cmd,
            cwd=cwd,
            stdin_bytes=stdin_bytes,
            env=env,
            timeout_s=timeout_s,
        )
    return _exec_posix_wait4(
        cmd,
        cwd=cwd,
        stdin_bytes=stdin_bytes,
        env=env,
        timeout_s=timeout_s,
    )


def _run_win32_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    stdin_bytes: bytes,
    env: Mapping[str, str],
    timeout_s: float,
) -> SubprocessResult:
    job_handle = _win32_create_job()
    t0 = time.perf_counter_ns()
    timed_out = False
    stdout = b""
    stderr = b""
    exit_code = -1
    peak_ram_mb: float | None = None
    try:
        with subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
        ) as proc:
            proc_handle = int(proc._handle)
            job_assigned = (
                job_handle is not None
                and _win32_assign_job(job_handle, proc_handle)
            )
            try:
                stdout, stderr = proc.communicate(
                    input=stdin_bytes if stdin_bytes else None,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                stdout, stderr = proc.communicate()
            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            exit_code = int(proc.returncode) if proc.returncode is not None else -1
            if job_assigned and job_handle is not None:
                peak_ram_mb = _win32_query_job_peak_mb(job_handle)
            if peak_ram_mb is None:
                peak_ram_mb = _win32_query_proc_peak_mb(proc_handle)
    finally:
        _win32_close_handle(job_handle)

    return SubprocessResult(
        exit_code=exit_code,
        stdout=stdout or b"",
        stderr=stderr or b"",
        wall_ms=wall_ms,
        peak_ram_mb=peak_ram_mb,
        timed_out=timed_out,
    )


def summarize_profile(
    latencies_ms: Sequence[float],
    ram_samples_mb: Sequence[float | None],
    timeout_count: int = 0,
) -> RuntimeProfile:
    """Compute pure-stdlib latency and peak-RAM profile."""
    n = len(latencies_ms)
    if n == 0:
        return RuntimeProfile(
            n=0,
            p50_ms=0.0,
            p95_ms=0.0,
            mean_ms=0.0,
            min_ms=0.0,
            max_ms=0.0,
            peak_ram_mb=None,
            timeout_count=timeout_count,
        )
    ordered = sorted(float(x) for x in latencies_ms)
    p95_idx = min(n - 1, math.ceil(0.95 * n) - 1)
    valid_ram = [float(r) for r in ram_samples_mb if r is not None and r > 0.0]
    med_ram = statistics.median(valid_ram) if valid_ram else None
    return RuntimeProfile(
        n=n,
        p50_ms=statistics.median(ordered),
        p95_ms=ordered[p95_idx],
        mean_ms=statistics.fmean(ordered),
        min_ms=ordered[0],
        max_ms=ordered[-1],
        peak_ram_mb=med_ram,
        timeout_count=timeout_count,
    )


class PairedSubprocessHarness:
    """Runs isolated paired baseline-vs-candidate subprocesses with A/B interleaving."""

    def run_once(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path,
        stdin_bytes: bytes = b"",
        env_overrides: Mapping[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> SubprocessResult:
        """Execute a single fresh OS subprocess and measure wall_ms and peak_ram_mb."""
        clean_env = _build_clean_env(env_overrides)
        if sys.platform == "win32":
            return _run_win32_subprocess(
                cmd,
                cwd=cwd,
                stdin_bytes=stdin_bytes,
                env=clean_env,
                timeout_s=timeout_s,
            )
        return _run_posix_subprocess(
            cmd,
            cwd=cwd,
            stdin_bytes=stdin_bytes,
            env=clean_env,
            timeout_s=timeout_s,
        )

    def _run_single_side(
        self,
        adapter: NativeSubsystemSpec,
        vector: ParityVector,
        config: EvalConfig,
        *,
        is_native: bool,
    ) -> tuple[SubprocessResult, Any]:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            workdir = Path(tmp)
            adapter.prepare_workdir(workdir, vector, config.repo_root)
            cmd = (
                adapter.build_candidate_cmd(config.candidate_exe, workdir, vector)
                if is_native
                else adapter.build_baseline_cmd(config.repo_root, workdir, vector)
            )
            res = self.run_once(
                cmd,
                cwd=workdir,
                stdin_bytes=vector.stdin_bytes,
                env_overrides=vector.env_overrides,
                timeout_s=float(vector.timeout_s),
            )
            outcome = adapter.normalize(
                res.exit_code, res.stdout, res.stderr, vector, workdir
            )
            return res, outcome

    def run_paired_trial(
        self,
        adapter: NativeSubsystemSpec,
        vector: ParityVector,
        config: EvalConfig,
        trial_index: int,
    ) -> PairedSample:
        """Run one interleaved A/B trial in separate isolated temp workdirs."""
        baseline_first = (trial_index % 2) == 0
        order = "baseline_first" if baseline_first else "candidate_first"
        if baseline_first:
            py_res, py_out = self._run_single_side(
                adapter, vector, config, is_native=False
            )
            nat_res, nat_out = self._run_single_side(
                adapter, vector, config, is_native=True
            )
        else:
            nat_res, nat_out = self._run_single_side(
                adapter, vector, config, is_native=True
            )
            py_res, py_out = self._run_single_side(
                adapter, vector, config, is_native=False
            )

        timed_out = bool(py_res.timed_out or nat_res.timed_out)
        parity_ok = (
            not timed_out
            and bool(py_out.matches(nat_out))
            and (py_res.exit_code == nat_res.exit_code)
        )
        parity_error: str | None = None
        if not parity_ok:
            parity_error = (
                "timeout"
                if timed_out
                else (
                    nat_out.error
                    or py_out.error
                    or f"outcome mismatch: python={py_out.verdict!r} native={nat_out.verdict!r}"
                )
            )
        return PairedSample(
            vector_id=str(vector.vector_id),
            trial_index=trial_index,
            order=order,
            python_wall_ms=py_res.wall_ms,
            native_wall_ms=nat_res.wall_ms,
            python_peak_ram_mb=py_res.peak_ram_mb,
            native_peak_ram_mb=nat_res.peak_ram_mb,
            python_exit_code=py_res.exit_code,
            native_exit_code=nat_res.exit_code,
            parity_ok=parity_ok,
            parity_error=parity_error,
            python_verdict=str(py_out.verdict),
            native_verdict=str(nat_out.verdict),
        )


# ---------------------------------------------------------------------------
# Statistical E-Value scoring & strict Pareto dominance oracle
# ---------------------------------------------------------------------------


def _evaluate_parity(samples: Sequence[PairedSample]) -> tuple[bool, ParitySummary]:
    total = len(samples)
    failed_vectors: list[dict[str, Any]] = []
    passed = 0
    for s in samples:
        ok = (
            s.parity_ok
            and s.native_exit_code == s.python_exit_code
            and s.parity_error is None
        )
        if ok:
            passed += 1
        else:
            failed_vectors.append(
                {
                    "vector_id": s.vector_id,
                    "python_exit_code": s.python_exit_code,
                    "native_exit_code": s.native_exit_code,
                    "error": s.parity_error or "parity_mismatch",
                    "python_verdict": s.python_verdict,
                    "native_verdict": s.native_verdict,
                }
            )
    failed = total - passed
    rate = (passed / total) if total > 0 else 0.0
    parity_ok = total > 0 and passed == total and not failed_vectors
    summary = ParitySummary(
        total=total,
        passed=passed,
        failed=failed,
        parity_rate=rate,
        failed_vectors=tuple(failed_vectors),
    )
    return parity_ok, summary


def _build_evalue_gate(
    samples: Sequence[PairedSample],
    alpha: float,
) -> tuple[MultiMetricEValueGateV2, bool]:
    ram_pairs = [
        (s.python_peak_ram_mb, s.native_peak_ram_mb)
        for s in samples
        if s.python_peak_ram_mb is not None and s.native_peak_ram_mb is not None
    ]
    axes: list[AxisSpec] = [
        AxisSpec(
            name="latency_ms",
            direction="lower_is_better",
            weight=2.0,
            primary=True,
            required=True,
            regression_tolerance=0.05,
        )
    ]
    has_ram = len(ram_pairs) > 0
    if has_ram:
        mean_ram_diff = statistics.fmean(py - nat for py, nat in ram_pairs)
        axes.append(
            AxisSpec(
                name="peak_ram_mb",
                direction="lower_is_better",
                weight=1.0,
                primary=True,
                required=(mean_ram_diff > 0.0),
                regression_tolerance=0.05,
            )
        )
    gate = MultiMetricEValueGateV2(
        alpha=alpha,
        alpha_spending="weighted",
        axes=axes,
    )
    for s in samples:
        gate.update_axis("latency_ms", s.python_wall_ms, s.native_wall_ms)
        if (
            has_ram
            and s.python_peak_ram_mb is not None
            and s.native_peak_ram_mb is not None
        ):
            gate.update_axis(
                "peak_ram_mb", s.python_peak_ram_mb, s.native_peak_ram_mb
            )
    return gate, has_ram


def _check_pareto_and_thresholds(
    py_prof: RuntimeProfile,
    nat_prof: RuntimeProfile,
    gate_verdict: GateVerdictReceipt,
    thresholds: GateThresholds,
    parity_rate: float,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    no_reg = (
        nat_prof.p50_ms <= py_prof.p50_ms + _EPS
        and nat_prof.p95_ms <= py_prof.p95_ms + _EPS
        and nat_prof.mean_ms <= py_prof.mean_ms + _EPS
    )
    strict_imp = (
        nat_prof.p50_ms < py_prof.p50_ms - _EPS
        or nat_prof.p95_ms < py_prof.p95_ms - _EPS
        or nat_prof.mean_ms < py_prof.mean_ms - _EPS
    )
    if py_prof.peak_ram_mb is not None and nat_prof.peak_ram_mb is not None:
        if nat_prof.peak_ram_mb > py_prof.peak_ram_mb + _EPS:
            no_reg = False
            reasons.append("peak_ram_regressed")
        if nat_prof.peak_ram_mb < py_prof.peak_ram_mb - _EPS:
            strict_imp = True

    if any(ax.regress_crossed for ax in gate_verdict.axes.values()):
        no_reg = False
        reasons.append("evalue_axis_regression_crossed")

    speedup = (
        (py_prof.p50_ms / nat_prof.p50_ms) if nat_prof.p50_ms > 0.0 else 0.0
    )
    if (
        thresholds.max_median_ms is not None
        and nat_prof.p50_ms > thresholds.max_median_ms
    ):
        no_reg = False
        reasons.append("exceeded_max_median_ms")
    if (
        thresholds.max_peak_ram_mb is not None
        and nat_prof.peak_ram_mb is not None
        and nat_prof.peak_ram_mb > thresholds.max_peak_ram_mb
    ):
        no_reg = False
        reasons.append("exceeded_max_peak_ram_mb")
    if (
        thresholds.min_speedup_vs_baseline is not None
        and speedup < thresholds.min_speedup_vs_baseline
    ):
        no_reg = False
        reasons.append("below_min_speedup_vs_baseline")
    if parity_rate < thresholds.min_parity_rate:
        no_reg = False
        reasons.append("below_min_parity_rate")
    if not strict_imp:
        reasons.append("no_strict_improvement")

    return (no_reg and strict_imp), reasons


class NativeParetoOracle:
    """Evaluates native candidates against Python baselines fail-closed."""

    def __init__(self, harness: PairedSubprocessHarness | None = None) -> None:
        self._harness = harness or PairedSubprocessHarness()

    def _make_verdict(
        self,
        *,
        meta: tuple[str, str, str],
        decision: tuple[str, bool, bool, tuple[str, ...]],
        profiles: tuple[ParitySummary, RuntimeProfile, RuntimeProfile, float],
        stats: tuple[float, float, GateVerdictReceipt],
        samples: Sequence[PairedSample],
    ) -> NativeParetoVerdict:
        subsystem, release_tag, commit_sha = meta
        verdict, pareto_dom, retire_ok, reasons = decision
        parity_summary, py_prof, nat_prof, speedup = profiles
        e_val, e_thresh, gv = stats
        return NativeParetoVerdict(
            schema_version=SCHEMA_VERSION,
            subsystem=subsystem,
            release_tag=release_tag,
            commit_sha=commit_sha,
            evaluated_utc=_utc_now_iso(),
            verdict=verdict,
            pareto_dominates=pareto_dom,
            retirement_authorized=retire_ok,
            reasons=reasons,
            parity=parity_summary,
            python_profile=py_prof,
            native_profile=nat_prof,
            speedup_p50=speedup,
            e_value=e_val,
            e_value_threshold=e_thresh,
            gate_decision=gv.decision.value,
            gate_verdict_dict=gv.to_dict(),
            samples=tuple(samples),
        )

    def _evaluate_verified_parity(
        self,
        gate: MultiMetricEValueGateV2,
        py_prof: RuntimeProfile,
        nat_prof: RuntimeProfile,
        thresholds: GateThresholds,
        parity_rate: float,
    ) -> tuple[str, bool, bool, tuple[str, ...], float, GateVerdictReceipt]:
        gv = gate.evaluate(critical_checks_ok=True)
        e_val = max((ax.e_promote for ax in gv.axes.values() if ax.primary), default=1.0)
        e_thresh = float(thresholds.e_value_threshold)
        pareto_ok, reasons = _check_pareto_and_thresholds(
            py_prof, nat_prof, gv, thresholds, parity_rate
        )
        if e_val < e_thresh:
            reasons.append("e_value_below_threshold")
        if gv.decision != GateDecision.PROMOTE:
            reasons.append(f"gate_decision_{gv.decision.value.lower()}")
        promote = pareto_ok and e_val >= e_thresh and gv.decision == GateDecision.PROMOTE
        final_reasons = tuple(reasons) if reasons else ("pareto_dominance_verified",)
        return (
            "PROMOTE" if promote else "REJECT",
            bool(pareto_ok),
            bool(promote),
            final_reasons,
            e_val,
            gv,
        )

    def score_samples(
        self,
        subsystem: str,
        samples: Sequence[PairedSample],
        thresholds: GateThresholds,
        *,
        release_tag: str = "unreleased",
        commit_sha: str = "unknown",
    ) -> NativeParetoVerdict:
        """Score pre-collected paired samples and emit a SHA-256 verdict."""
        parity_ok, parity_summary = _evaluate_parity(samples)
        py_prof = summarize_profile(
            [s.python_wall_ms for s in samples],
            [s.python_peak_ram_mb for s in samples],
        )
        nat_prof = summarize_profile(
            [s.native_wall_ms for s in samples],
            [s.native_peak_ram_mb for s in samples],
        )
        speedup = (py_prof.p50_ms / nat_prof.p50_ms) if nat_prof.p50_ms > 0.0 else 0.0
        gate, _ = _build_evalue_gate(samples, alpha=float(thresholds.alpha))
        e_thresh = float(thresholds.e_value_threshold)
        meta = (subsystem, release_tag, commit_sha)
        profiles = (parity_summary, py_prof, nat_prof, speedup)

        # Step 1: Absolute fail-closed parity invariant (unconditional veto).
        if not parity_ok:
            gv = gate.evaluate(critical_checks_ok=False)
            return self._make_verdict(
                meta=meta,
                decision=("REJECT", False, False, ("parity_invariant_violated",)),
                profiles=profiles,
                stats=(1.0, e_thresh, gv),
                samples=samples,
            )

        # Step 2 & 3: Anytime-valid e-value + strict Pareto dominance.
        verdict, pareto_ok, promote, reasons, e_val, gv = self._evaluate_verified_parity(
            gate, py_prof, nat_prof, thresholds, parity_summary.parity_rate
        )
        return self._make_verdict(
            meta=meta,
            decision=(verdict, pareto_ok, promote, reasons),
            profiles=profiles,
            stats=(e_val, e_thresh, gv),
            samples=samples,
        )

    def evaluate(
        self,
        adapter: NativeSubsystemSpec,
        config: EvalConfig,
    ) -> NativeParetoVerdict:
        """Execute warmup + measured interleaved A/B trials and score."""
        vectors = list(adapter.load_vectors(config.repo_root))
        if config.limit is not None:
            vectors = vectors[: config.limit]
        thresholds = adapter.thresholds
        warmups = (
            int(config.warmup_runs)
            if config.warmup_runs is not None
            else int(thresholds.warmup_runs)
        )
        measured = (
            int(config.measured_runs)
            if config.measured_runs is not None
            else int(thresholds.measured_runs)
        )

        warmup_idx = 0
        for _ in range(max(0, warmups)):
            for vec in vectors:
                self._harness.run_paired_trial(adapter, vec, config, warmup_idx)
                warmup_idx += 1

        samples: list[PairedSample] = []
        for _ in range(max(1, measured)):
            for vec in vectors:
                samples.append(
                    self._harness.run_paired_trial(adapter, vec, config, len(samples))
                )

        return self.score_samples(
            subsystem=str(adapter.name),
            samples=samples,
            thresholds=thresholds,
            release_tag=config.release_tag,
            commit_sha=config.commit_sha,
        )


# ---------------------------------------------------------------------------
# Cryptographic attestation & SignedParetoLeaderboard integration
# ---------------------------------------------------------------------------


def build_native_oracle_manifest(
    *,
    evaluator_version: str = "1.0",
    policy_digest_sha256: str | None = None,
) -> EvaluatorManifest:
    """Build the immutable ``EvaluatorManifest`` for the Native Pareto Oracle."""
    policy_digest = policy_digest_sha256 or (
        f"sha256:{_sha256_canonical({'evaluator_id': EVALUATOR_ID, 'schema_version': SCHEMA_VERSION})}"
    )
    return EvaluatorManifest(
        evaluator_id=EVALUATOR_ID,
        evaluator_version=str(evaluator_version),
        code_digest_sha256=_source_code_digest(),
        allowed_receipt_kinds=(RECEIPT_KIND,),
        policy_digest_sha256=str(policy_digest),
    )


def attest_native_pareto_verdict(
    verdict: NativeParetoVerdict,
    signing_key: bytes | str,
    *,
    manifest: EvaluatorManifest | None = None,
    nonce: str | None = None,
    ttl_seconds: int = 3600,
) -> NativeParetoVerdict:
    """Attach a signed ``EvalReceiptCapsule`` to ``verdict``."""
    active_manifest = manifest or build_native_oracle_manifest()
    payload = verdict.canonical_payload()
    payload["receipt_sha256"] = verdict.receipt_sha256
    capsule: EvalReceiptCapsule = attest_eval_receipt(
        payload,
        active_manifest,
        signing_key,
        nonce=nonce,
        receipt_kind=RECEIPT_KIND,
        ttl_seconds=ttl_seconds,
    )
    return replace(verdict, proof_capsule=capsule.to_dict())


def _verify_result(
    ok: bool,
    reason: str,
    sha_valid: bool,
    capsule_valid: bool,
    code: str,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "reason": reason,
        "receipt_sha256_valid": sha_valid,
        "capsule_valid": capsule_valid,
        "capsule_reason_code": code,
    }


def verify_native_pareto_verdict(
    verdict_dict: Mapping[str, Any],
    signing_key: bytes | str,
    *,
    expected_manifest: EvaluatorManifest | None = None,
    seen_nonces: ReceiptReplayGuard | set[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed verification of receipt_sha256 and attached EvalReceiptCapsule."""
    claimed_sha = str(verdict_dict.get("receipt_sha256", ""))
    canonical = {
        k: v
        for k, v in verdict_dict.items()
        if k not in ("receipt_sha256", "proof_capsule")
    }
    expected_sha = _sha256_canonical(canonical)
    if not (bool(claimed_sha) and hmac.compare_digest(claimed_sha, expected_sha)):
        return _verify_result(False, "receipt_sha256_mismatch", False, False, "SKIPPED")

    capsule_raw = verdict_dict.get("proof_capsule")
    if not isinstance(capsule_raw, Mapping):
        return _verify_result(False, "missing_proof_capsule", True, False, "MISSING_CAPSULE")

    manifest = expected_manifest or build_native_oracle_manifest()
    res = verify_eval_receipt_capsule(
        capsule_raw,
        manifest,
        signing_key,
        seen_nonces=seen_nonces,
    )
    if not res.valid:
        return _verify_result(
            False, f"capsule_invalid:{res.reason_code}", True, False, res.reason_code
        )

    cap_payload = capsule_raw.get("receipt_payload")
    expected_cap_payload = {**canonical, "receipt_sha256": claimed_sha}
    if not isinstance(cap_payload, Mapping) or _canonical_json(cap_payload) != _canonical_json(expected_cap_payload):
        return _verify_result(False, "capsule_payload_mismatch", True, False, "PAYLOAD_MISMATCH")

    return _verify_result(True, "ok", True, True, res.reason_code)


def to_leaderboard_metrics(verdict: NativeParetoVerdict) -> ReleaseMetrics:
    """Project a ``NativeParetoVerdict`` onto ``ReleaseMetrics``."""
    med_ms = max(float(verdict.native_profile.p50_ms), 1e-6)
    extra: dict[str, float] = {
        "speedup_p50": float(verdict.speedup_p50),
        "e_value": float(verdict.e_value),
        "parity_rate": float(verdict.parity.parity_rate),
    }
    if verdict.native_profile.peak_ram_mb is not None:
        extra["peak_ram_mb"] = float(verdict.native_profile.peak_ram_mb)
    return ReleaseMetrics(
        quality_score=max(0.0, min(1.0, float(verdict.parity.parity_rate))),
        median_latency_ms=med_ms,
        cost_per_task_usd=0.0,
        effective_parallelism=max(1.0, float(verdict.speedup_p50)),
        extra_metrics=extra,
    )


def _reconstruct_gate_verdict(raw: Mapping[str, Any]) -> GateVerdictReceipt | None:
    if not raw or "decision" not in raw:
        return None
    axes: dict[str, AxisVerdict] = {}
    for name, ax in dict(raw.get("axes") or {}).items():
        cs_raw = ax["confidence_sequence"]
        axes[str(name)] = AxisVerdict(
            name=str(ax["name"]),
            direction=str(ax["direction"]),
            primary=bool(ax["primary"]),
            required=bool(ax["required"]),
            n=int(ax["n"]),
            mean_delta=float(ax["mean_delta"]),
            e_promote=float(ax["e_promote"]),
            e_regress=float(ax["e_regress"]),
            alpha_promote=float(ax["alpha_promote"]),
            alpha_regress=float(ax["alpha_regress"]),
            threshold_promote=float(ax["threshold_promote"]),
            threshold_regress=float(ax["threshold_regress"]),
            promote_crossed=bool(ax["promote_crossed"]),
            regress_crossed=bool(ax["regress_crossed"]),
            hard_floor_violated=bool(ax["hard_floor_violated"]),
            confidence_sequence=ConfidenceSequenceState(
                lower=float(cs_raw["lower"]),
                upper=float(cs_raw["upper"]),
                mean_estimate=float(cs_raw["mean_estimate"]),
                n=int(cs_raw["n"]),
                alpha=float(cs_raw["alpha"]),
            ),
        )
    return GateVerdictReceipt(
        schema_version=str(raw.get("schema_version", "2.0")),
        decision=GateDecision(str(raw["decision"])),
        alpha=float(raw.get("alpha", 0.05)),
        alpha_spending=str(raw.get("alpha_spending", "weighted")),
        reasons=tuple(str(r) for r in (raw.get("reasons") or ())),
        recommended_focus=tuple(str(r) for r in (raw.get("recommended_focus") or ())),
        axes=axes,
        evaluated_utc=str(raw.get("evaluated_utc", _utc_now_iso())),
        metadata=dict(raw.get("metadata") or {}),
        receipt_sha256=str(raw.get("receipt_sha256", "")),
    )


def record_on_leaderboard(
    verdict: NativeParetoVerdict,
    leaderboard: SignedParetoLeaderboard,
    *,
    signing_key: str | None = None,
    allow_backfill: bool = False,
) -> tuple[SignedLeaderboardEntry | None, dict[str, Any]]:
    """Fail-closed recording of an authorized native promotion on the leaderboard."""
    if not verdict.retirement_authorized:
        return (
            None,
            {
                "approved": False,
                "reason": "retirement_not_authorized",
                "verdict": verdict.verdict,
                "receipt_sha256": verdict.receipt_sha256,
            },
        )
    metrics = to_leaderboard_metrics(verdict)
    gate_receipt = _reconstruct_gate_verdict(verdict.gate_verdict_dict)
    return leaderboard.append_verified_promotion(
        release_tag=verdict.release_tag,
        commit_sha=verdict.commit_sha,
        metrics=metrics,
        evidence_sha256=verdict.receipt_sha256,
        evalue_verdict=gate_receipt,
        critical_checks_ok=verdict.parity.exact_match,
        require_evalue_promote=True,
        evidence_class="native_pareto_verified",
        recorded_utc=verdict.evaluated_utc,
        allow_backfill=allow_backfill,
        signing_key=signing_key,
    )


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="native_pareto_oracle",
        description="Run Native vs Python Pareto Dominance Oracle.",
    )
    parser.add_argument("--subsystem", required=True, help="Adapter subsystem name.")
    parser.add_argument("--candidate", required=True, help="Path to native executable.")
    parser.add_argument("--repo-root", default=".", help="Repository root path.")
    parser.add_argument("--release-tag", default=None, help="Release tag for verdict.")
    parser.add_argument("--commit-sha", default="unknown", help="Git commit SHA.")
    parser.add_argument("--warmup-runs", type=int, default=None)
    parser.add_argument("--measured-runs", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None, help="Optional vector limit.")
    parser.add_argument("--json", action="store_true", help="Emit JSON verdict to stdout.")
    parser.add_argument("--out", default=None, help="Optional JSON output path.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for running the Native Pareto Oracle."""
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
    from fractalpus.arena.native_adapters import get_native_adapter

    adapter = get_native_adapter(args.subsystem)
    config = EvalConfig(
        repo_root=Path(args.repo_root).resolve(),
        candidate_exe=Path(args.candidate).resolve(),
        release_tag=args.release_tag or _resolve_default_release_tag(),
        commit_sha=str(args.commit_sha),
        warmup_runs=args.warmup_runs,
        measured_runs=args.measured_runs,
        limit=args.limit,
    )
    oracle = NativeParetoOracle()
    verdict = oracle.evaluate(adapter, config)
    payload = json.dumps(verdict.to_dict(), indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0 if verdict.retirement_authorized else 1


if __name__ == "__main__":
    raise SystemExit(main())
