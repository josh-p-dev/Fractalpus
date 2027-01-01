"""Ephemeral isolated speculative git worktree race with OS pressure gating."""

from __future__ import annotations

import ctypes
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .candidate_pruner import PruningReceipt, SpeculativeCandidatePruner
from .uncertainty_gate import SpeculationArmV1, SpeculationPlanV1

_PRESSURE_POLL_INTERVAL_S = 0.25
_PRESSURE_BACKOFF_WINDOW_S = 30.0
_CPU_SAMPLE_INTERVAL_S = 0.05
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _default_worktree_base() -> Path:
    if os.name == "nt":
        return Path("C:/Fractalpus-worktrees")
    return Path(tempfile.gettempdir()) / "fractalpus-spec-worktrees"


def _sanitize_token(value: str) -> str:
    cleaned = _SANITIZE_RE.sub("-", value.strip()).strip("-._")
    return cleaned or "arm"


def _run_git(
    repo_or_wt: Path,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(repo_or_wt), *args],
        input=input_bytes,
        capture_output=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed in {repo_or_wt}: {detail}")
    return proc


def _windows_free_ram_mb() -> float | None:
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status.ullAvailPhys / (1024.0 * 1024.0)


def _windows_cpu_pct() -> float | None:
    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_ulong),
            ("dwHighDateTime", ctypes.c_ulong),
        ]

    def _to_int(ft: _FileTime) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    idle1, kern1, user1 = _FileTime(), _FileTime(), _FileTime()
    if not kernel32.GetSystemTimes(
        ctypes.byref(idle1), ctypes.byref(kern1), ctypes.byref(user1)
    ):
        return None

    time.sleep(_CPU_SAMPLE_INTERVAL_S)

    idle2, kern2, user2 = _FileTime(), _FileTime(), _FileTime()
    if not kernel32.GetSystemTimes(
        ctypes.byref(idle2), ctypes.byref(kern2), ctypes.byref(user2)
    ):
        return None

    idle_delta = _to_int(idle2) - _to_int(idle1)
    kern_delta = _to_int(kern2) - _to_int(kern1)
    user_delta = _to_int(user2) - _to_int(user1)
    total_delta = kern_delta + user_delta
    if total_delta <= 0:
        return 0.0
    busy = max(0, total_delta - idle_delta)
    return min(100.0, (busy / total_delta) * 100.0)


def _proc_meminfo_free_ram_mb() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    values: dict[str, float] = {}
    for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            try:
                values[parts[0][:-1]] = float(parts[1])
            except ValueError:
                continue
    avail_kb = values.get("MemAvailable")
    if avail_kb is None:
        avail_kb = values.get("MemFree")
    if avail_kb is None:
        return None
    return avail_kb / 1024.0


def _posix_cpu_pct() -> float | None:
    if not hasattr(os, "getloadavg"):
        return None
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        return None
    cpus = os.cpu_count() or 1
    return min(100.0, max(0.0, (load1 / cpus) * 100.0))


def read_system_pressure() -> dict[str, Any]:
    """Sample real OS memory and CPU telemetry without mocking."""
    try:
        import psutil  # type: ignore[import-untyped]

        free_ram_mb = round(psutil.virtual_memory().available / (1024.0 * 1024.0), 2)
        cpu_pct = round(float(psutil.cpu_percent(interval=_CPU_SAMPLE_INTERVAL_S)), 2)
        return {
            "free_ram_mb": free_ram_mb,
            "cpu_pct": cpu_pct,
            "source": "psutil",
        }
    except Exception:  # noqa: BLE001, S110
        pass

    if os.name == "nt":
        try:
            ram = _windows_free_ram_mb()
            cpu = _windows_cpu_pct()
            if ram is not None or cpu is not None:
                return {
                    "free_ram_mb": round(ram, 2) if ram is not None else None,
                    "cpu_pct": round(cpu, 2) if cpu is not None else None,
                    "source": "windows_ctypes",
                }
        except Exception:  # noqa: BLE001, S110
            pass
    else:
        try:
            ram = _proc_meminfo_free_ram_mb()
            cpu = _posix_cpu_pct()
            if ram is not None or cpu is not None:
                return {
                    "free_ram_mb": round(ram, 2) if ram is not None else None,
                    "cpu_pct": round(cpu, 2) if cpu is not None else None,
                    "source": "proc_meminfo",
                }
        except Exception:  # noqa: BLE001, S110
            pass

    return {
        "free_ram_mb": None,
        "cpu_pct": None,
        "source": "unavailable",
    }


@dataclass
class CandidateOutcome:
    """Captured execution outcome and diff telemetry for one speculative arm."""

    arm_id: str
    model_family: str
    branch_name: str
    worktree_path: str
    status: str
    diff_patch: str
    files_changed: list[str]
    insertions: int
    deletions: int
    net_loc_delta: int
    latency_ms: float
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "model_family": self.model_family,
            "branch_name": self.branch_name,
            "worktree_path": self.worktree_path,
            "status": self.status,
            "diff_patch": self.diff_patch,
            "files_changed": list(self.files_changed),
            "insertions": self.insertions,
            "deletions": self.deletions,
            "net_loc_delta": self.net_loc_delta,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "metadata": dict(self.metadata),
        }


def verify_zero_leaked_worktrees(
    repo_root: Path | str,
    *,
    prefix: str = "spec-",
) -> dict[str, Any]:
    """Inspect git worktrees and spec branches to confirm zero leaked artifacts."""
    root = Path(repo_root).resolve()

    wt_proc = _run_git(root, ["worktree", "list", "--porcelain"], check=False)
    leaked_worktrees: list[str] = []
    if wt_proc.returncode == 0:
        for line in wt_proc.stdout.decode("utf-8", errors="replace").splitlines():
            if line.startswith("worktree "):
                raw_path = line[len("worktree ") :].strip()
                wt_path = Path(raw_path)
                if wt_path.resolve() == root:
                    continue
                if wt_path.name.startswith(prefix):
                    leaked_worktrees.append(raw_path)

    br_proc = _run_git(root, ["branch", "--list", "spec/*"], check=False)
    leaked_branches: list[str] = []
    if br_proc.returncode == 0:
        for line in br_proc.stdout.decode("utf-8", errors="replace").splitlines():
            branch = line.lstrip("*+ ").strip()
            if branch:
                leaked_branches.append(branch)

    return {
        "clean": not leaked_worktrees and not leaked_branches,
        "leaked_worktrees": leaked_worktrees,
        "leaked_branches": leaked_branches,
    }


def _parse_numstat(numstat_text: str) -> tuple[list[str], int, int]:
    files_changed: list[str] = []
    insertions = 0
    deletions = 0
    for line in numstat_text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        ins_raw, del_raw, path = parts
        files_changed.append(path)
        if ins_raw.isdigit():
            insertions += int(ins_raw)
        if del_raw.isdigit():
            deletions += int(del_raw)
    return files_changed, insertions, deletions


class SpeculativeWorktreeRace:
    """Create, execute in parallel under OS pressure gating, and cleanly tear down spec worktrees."""

    def __init__(
        self,
        repo_root: Path | str,
        plan_or_arms: SpeculationPlanV1 | Sequence[SpeculationArmV1],
        *,
        worktree_base: Path | str | None = None,
        base_ref: str = "HEAD",
        ram_min_free_mb: float = 512.0,
        cpu_high_water_pct: float = 92.0,
        run_id: str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        if isinstance(plan_or_arms, SpeculationPlanV1):
            self.arms: list[SpeculationArmV1] = list(plan_or_arms.diverse_arms)
        elif hasattr(plan_or_arms, "diverse_arms"):
            self.arms = list(plan_or_arms.diverse_arms)  # type: ignore[union-attr]
        else:
            self.arms = list(plan_or_arms)

        self.worktree_base = (
            Path(worktree_base).resolve()
            if worktree_base is not None
            else _default_worktree_base()
        )
        self.base_ref = base_ref
        if (
            isinstance(ram_min_free_mb, bool)
            or not isinstance(ram_min_free_mb, (int, float))
            or not math.isfinite(float(ram_min_free_mb))
            or float(ram_min_free_mb) < 0.0
        ):
            raise ValueError(
                f"ram_min_free_mb must be a finite non-negative real number, got {ram_min_free_mb!r}"
            )
        if (
            isinstance(cpu_high_water_pct, bool)
            or not isinstance(cpu_high_water_pct, (int, float))
            or not math.isfinite(float(cpu_high_water_pct))
            or not (0.0 <= float(cpu_high_water_pct) <= 100.0)
        ):
            raise ValueError(
                f"cpu_high_water_pct must be a finite real number in [0.0, 100.0], got {cpu_high_water_pct!r}"
            )
        self.ram_min_free_mb = float(ram_min_free_mb)
        self.cpu_high_water_pct = float(cpu_high_water_pct)
        self.run_id = _sanitize_token(run_id) if run_id else uuid.uuid4().hex[:8]

        self._created_worktrees: list[tuple[SpeculationArmV1, str, Path]] = []
        self._created_branches: list[str] = []
        self._outcomes: list[CandidateOutcome] = []
        self._pruner = SpeculativeCandidatePruner(
            ram_min_free_mb=self.ram_min_free_mb,
            cpu_high_water_pct=self.cpu_high_water_pct,
        )
        self._last_pruning_receipt: PruningReceipt | None = None
        self._pressure_lock = threading.Lock()

    @property
    def outcomes(self) -> list[CandidateOutcome]:
        return list(self._outcomes)

    @property
    def last_pruning_receipt(self) -> PruningReceipt | None:
        return self._last_pruning_receipt

    @property
    def worktrees(self) -> dict[str, Path]:
        return {arm.arm_id: path for arm, _branch, path in self._created_worktrees}

    def __enter__(self) -> SpeculativeWorktreeRace:  # noqa: PYI034
        self.worktree_base.mkdir(parents=True, exist_ok=True)
        seen_tokens: set[str] = set()
        try:
            for idx, arm in enumerate(self.arms):
                token = _sanitize_token(arm.arm_id)
                if token in seen_tokens:
                    token = f"{token}-{idx}"
                seen_tokens.add(token)

                wt_path = self.worktree_base / f"spec-{self.run_id}-{token}"
                branch_name = f"spec/{self.run_id}/{token}"
                _run_git(
                    self.repo_root,
                    ["worktree", "add", "-b", branch_name, str(wt_path), self.base_ref],
                    check=True,
                )
                self._created_branches.append(branch_name)
                self._created_worktrees.append((arm, branch_name, wt_path))
        except BaseException:
            self.cleanup()
            raise
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> Literal[False]:
        self.cleanup()
        return False

    def cleanup(self) -> None:
        """Remove all created worktrees via git and delete temporary spec branches.

        Isolates per-worktree and per-branch failures so every remaining worktree,
        branch, and ``git worktree prune`` step is still attempted without raising.
        Never uses ``rm -rf`` and never mutates the primary root checkout.
        """
        remaining_worktrees = list(self._created_worktrees)
        remaining_branches = list(self._created_branches)
        self._created_worktrees = []
        self._created_branches = []

        for _arm, _branch, wt_path in remaining_worktrees:
            try:
                _run_git(
                    self.repo_root,
                    ["worktree", "remove", "--force", str(wt_path)],
                    check=False,
                )
            except Exception:  # noqa: BLE001, S110
                pass

        for branch_name in remaining_branches:
            try:
                _run_git(
                    self.repo_root,
                    ["branch", "-D", branch_name],
                    check=False,
                )
            except Exception:  # noqa: BLE001, S110
                pass

        try:
            _run_git(self.repo_root, ["worktree", "prune"], check=False)
        except Exception:  # noqa: BLE001, S110
            pass

    def _wait_for_capacity(self) -> dict[str, Any]:
        start = time.perf_counter()
        polls = 0
        pressure = read_system_pressure()
        polls += 1
        while self._under_pressure(pressure):
            elapsed = time.perf_counter() - start
            if elapsed >= _PRESSURE_BACKOFF_WINDOW_S:
                break
            time.sleep(_PRESSURE_POLL_INTERVAL_S)
            pressure = read_system_pressure()
            polls += 1
        waited_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return {**pressure, "waited_ms": waited_ms, "polls": polls}

    def _under_pressure(self, pressure: dict[str, Any]) -> bool:
        free_ram = pressure.get("free_ram_mb")
        cpu_pct = pressure.get("cpu_pct")
        ram_low = False
        if free_ram is not None:
            if (
                isinstance(free_ram, bool)
                or not isinstance(free_ram, (int, float))
                or not math.isfinite(float(free_ram))
            ):
                return True
            ram_low = float(free_ram) < self.ram_min_free_mb
        cpu_high = False
        if cpu_pct is not None:
            if (
                isinstance(cpu_pct, bool)
                or not isinstance(cpu_pct, (int, float))
                or not math.isfinite(float(cpu_pct))
            ):
                return True
            cpu_high = float(cpu_pct) > self.cpu_high_water_pct
        return ram_low or cpu_high

    def _capture_diff(self, worktree_path: Path) -> tuple[str, list[str], int, int]:
        _run_git(worktree_path, ["add", "-A"], check=True)
        diff_proc = _run_git(
            worktree_path,
            ["diff", "--cached", "--binary", self.base_ref],
            check=True,
        )
        numstat_proc = _run_git(
            worktree_path,
            ["diff", "--cached", "--numstat", self.base_ref],
            check=True,
        )
        diff_patch = diff_proc.stdout.decode("utf-8", errors="replace")
        numstat_text = numstat_proc.stdout.decode("utf-8", errors="replace")
        files_changed, insertions, deletions = _parse_numstat(numstat_text)
        return diff_patch, files_changed, insertions, deletions

    def _run_arm(
        self,
        arm: SpeculationArmV1,
        branch_name: str,
        worktree_path: Path,
        executor_fn: Callable[[SpeculationArmV1, Path], Any],
    ) -> CandidateOutcome:
        with self._pressure_lock:
            pressure = self._wait_for_capacity()

        t0 = time.perf_counter()
        status = "completed"
        error: str | None = None
        metadata: dict[str, Any] = {"system_pressure": pressure}
        try:
            result = executor_fn(arm, worktree_path)
            if isinstance(result, dict):
                metadata["result"] = result
        except TimeoutError as exc:
            status = "timeout"
            error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        diff_patch = ""
        files_changed: list[str] = []
        insertions = 0
        deletions = 0
        try:
            diff_patch, files_changed, insertions, deletions = self._capture_diff(
                worktree_path
            )
        except Exception as exc:  # noqa: BLE001
            if error is None:
                error = f"{type(exc).__name__}: {exc}"
                status = "error"
            else:
                metadata["diff_capture_error"] = f"{type(exc).__name__}: {exc}"

        return CandidateOutcome(
            arm_id=arm.arm_id,
            model_family=arm.model_family,
            branch_name=branch_name,
            worktree_path=str(worktree_path),
            status=status,
            diff_patch=diff_patch,
            files_changed=files_changed,
            insertions=insertions,
            deletions=deletions,
            net_loc_delta=insertions - deletions,
            latency_ms=latency_ms,
            error=error,
            metadata=metadata,
        )

    def prune_outcomes(
        self,
        *,
        pressure_snapshot: dict[str, Any] | None = None,
    ) -> PruningReceipt:
        """Evaluate current race outcomes using the backpressure-aware candidate pruner."""
        snapshot = (
            dict(pressure_snapshot)
            if pressure_snapshot is not None
            else read_system_pressure()
        )
        receipt = self._pruner.prune(self._outcomes, pressure_snapshot=snapshot)
        self._last_pruning_receipt = receipt
        return receipt

    def run(
        self,
        executor_fn: Callable[[SpeculationArmV1, Path], Any],
        *,
        pre_cleanup_hook: Callable[[list[CandidateOutcome]], Any] | None = None,
    ) -> list[CandidateOutcome]:
        """Execute all arms in parallel across isolated worktrees and capture diffs."""
        if not self._created_worktrees:
            self._outcomes = []
            self._last_pruning_receipt = self._pruner.prune(
                self._outcomes, pressure_snapshot={}
            )
            if pre_cleanup_hook is not None:
                pre_cleanup_hook(self._outcomes)
            return list(self._outcomes)

        with ThreadPoolExecutor(
            max_workers=max(1, len(self._created_worktrees))
        ) as pool:
            futures = [
                pool.submit(self._run_arm, arm, branch_name, wt_path, executor_fn)
                for arm, branch_name, wt_path in self._created_worktrees
            ]
            outcomes = [future.result() for future in futures]

        self._outcomes = outcomes
        last_pressure: dict[str, Any] = {}
        for outcome in outcomes:
            if isinstance(outcome.metadata, dict):
                maybe_pressure = outcome.metadata.get("system_pressure")
                if isinstance(maybe_pressure, dict):
                    last_pressure = maybe_pressure
        self._last_pruning_receipt = self._pruner.prune(
            outcomes, pressure_snapshot=last_pressure
        )
        if pre_cleanup_hook is not None:
            pre_cleanup_hook(outcomes)
        return list(outcomes)

    def _find_outcome(self, winner_arm_id: str) -> CandidateOutcome:
        for outcome in self._outcomes:
            if outcome.arm_id == winner_arm_id:
                return outcome
        raise KeyError(f"Unknown arm_id {winner_arm_id!r} in race outcomes")

    def export_winner_patch(
        self,
        winner_arm_id: str,
        output_path: Path | str | None = None,
    ) -> str:
        """Return (and optionally write) the unified diff patch for the winning arm."""
        outcome = self._find_outcome(winner_arm_id)
        if output_path is not None:
            dest = Path(output_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w", encoding="utf-8", newline="") as handle:
                handle.write(outcome.diff_patch)
        return outcome.diff_patch

    def apply_winner_patch(
        self,
        winner_arm_id: str,
        target_repo: Path | str | None = None,
    ) -> bool:
        """Apply the winning arm's unified diff patch onto target_repo (or repo_root)."""
        outcome = self._find_outcome(winner_arm_id)
        if outcome.status != "completed":
            raise ValueError(
                f"Cannot apply patch from non-completed arm {winner_arm_id!r} (status={outcome.status!r})"
            )
        if not outcome.diff_patch.strip():
            return True
        dest = Path(target_repo).resolve() if target_repo is not None else self.repo_root
        proc = _run_git(
            dest,
            ["apply", "--whitespace=nowarn", "-"],
            input_bytes=outcome.diff_patch.encode("utf-8"),
            check=False,
        )
        return proc.returncode == 0


__all__ = [
    "CandidateOutcome",
    "SpeculativeWorktreeRace",
    "read_system_pressure",
    "verify_zero_leaked_worktrees",
]
