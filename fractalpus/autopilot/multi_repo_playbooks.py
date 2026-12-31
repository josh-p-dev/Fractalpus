"""Zero-touch autonomous self-healing downstream playbooks across enrolled repositories.

Provides:
- ``FleetConcurrencyGovernor``: resource-governed fleet concurrency based strictly on
  live OS RAM, CPU headroom, and HTTP-429 ``Retry-After`` signals.
- ``triage_repo_prs``: deterministic PR triage into actionable buckets.
- ``recover_repo_ci``: transient vs deterministic CI failure classification and bounded
  remediation/escalation planning.
- ``converge_repo_upgrade``: rollback-safe version and wheel SHA-256 convergence checks.
- ``heal_repo_stale_locks``: dead/corrupt PID lock reclamation via
  ``fractalpus.autopilot.cross_os_proc`` while strictly preserving live PID locks and
  active worktrees.
- ``run_repo_playbooks`` / ``run_fleet_playbooks``: fault-isolated execution across
  one or N enrolled repositories.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.cross_os_proc import (
    inspect_pid_lock,
    is_pid_alive,
    reclaim_stale_lockfile,
)
from fractalpus.autopilot.native_play_lint_bridge import (
    lint_playbook as _lint_playbook_spec,
)

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    psutil = None

PLAYBOOK_NAMES: tuple[str, ...] = (
    "pr_triage",
    "ci_recovery",
    "upgrade_convergence",
    "stale_lock_healing",
)

TRANSIENT_FAILURE_MARKERS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "429",
    "502",
    "503",
    "504",
    "rate limit",
    "connection reset",
    "flaky",
    "transient",
)

__all__ = [
    "PLAYBOOK_NAMES",
    "FleetConcurrencyGovernor",
    "ResourceSnapshot",
    "converge_repo_upgrade",
    "heal_repo_stale_locks",
    "recover_repo_ci",
    "run_fleet_playbooks",
    "run_repo_playbooks",
    "triage_repo_prs",
]


class _Win32MemoryStatusEx(ctypes.Structure):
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


def _probe_available_ram_mb() -> float | None:
    """Probe live available system RAM in MB (psutil -> Win32 -> /proc/meminfo)."""
    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            return round(float(vm.available) / (1024.0 * 1024.0), 2)
        except (OSError, AttributeError, ValueError, RuntimeError):
            pass

    if os.name == "nt":
        try:
            status = _Win32MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_Win32MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(float(status.ullAvailPhys) / (1024.0 * 1024.0), 2)
        except (AttributeError, OSError, ValueError):
            pass

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        kb = float(parts[1])
                        return round(kb / 1024.0, 2)
        except (OSError, ValueError):
            pass

    return None


def _probe_cpu_percent() -> float | None:
    """Probe live CPU utilization percent (psutil -> os.getloadavg fallback)."""
    if psutil is not None:
        try:
            return round(float(psutil.cpu_percent(interval=None)), 2)
        except (OSError, AttributeError, ValueError, RuntimeError):
            pass

    getloadavg = getattr(os, "getloadavg", None)
    if callable(getloadavg):
        try:
            load1, _, _ = getloadavg()
            cores = max(1, os.cpu_count() or 1)
            return round(min(100.0, max(0.0, (float(load1) / float(cores)) * 100.0)), 2)
        except OSError:
            pass

    return None


@dataclass(frozen=True)
class ResourceSnapshot:
    """Point-in-time OS resource and rate-limit snapshot for fleet governance."""

    available_ram_mb: float | None
    cpu_percent: float | None
    retry_after_remaining_sec: float
    recommended_concurrency: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _require_finite_float(value: float, name: str) -> float:
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return val


class FleetConcurrencyGovernor:
    """Computes fleet worker concurrency strictly from live OS RAM/CPU/429 headroom."""

    def __init__(
        self,
        *,
        ram_per_worker_mb: float = 128.0,
        min_free_ram_mb: float = 256.0,
        cpu_high_watermark_pct: float = 85.0,
        ram_probe: Callable[[], float | None] | None = None,
        cpu_probe: Callable[[], float | None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.ram_per_worker_mb = max(1.0, _require_finite_float(ram_per_worker_mb, "ram_per_worker_mb"))
        self.min_free_ram_mb = max(0.0, _require_finite_float(min_free_ram_mb, "min_free_ram_mb"))
        self.cpu_high_watermark_pct = max(
            1.0,
            min(100.0, _require_finite_float(cpu_high_watermark_pct, "cpu_high_watermark_pct")),
        )
        self._ram_probe = ram_probe or _probe_available_ram_mb
        self._cpu_probe = cpu_probe or _probe_cpu_percent
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._retry_after_deadline: float = 0.0

    def record_rate_limit(self, retry_after_sec: float) -> float:
        """Record an HTTP-429 Retry-After window and return the resulting deadline."""
        delay = max(0.0, _require_finite_float(retry_after_sec, "retry_after_sec"))
        with self._lock:
            candidate = self._clock() + delay
            self._retry_after_deadline = max(self._retry_after_deadline, candidate)
            return self._retry_after_deadline

    def retry_after_remaining(self) -> float:
        """Return remaining Retry-After backoff seconds (>= 0.0)."""
        with self._lock:
            remaining = self._retry_after_deadline - self._clock()
        return round(max(0.0, remaining), 6)

    def snapshot(self, pending_repos: int) -> ResourceSnapshot:
        """Evaluate live OS RAM, CPU, and 429 headroom for ``pending_repos``."""
        pending = max(0, int(pending_repos))
        ram_mb = self._ram_probe()
        if ram_mb is not None and not math.isfinite(float(ram_mb)):
            ram_mb = None
        cpu_pct = self._cpu_probe()
        if cpu_pct is not None and not math.isfinite(float(cpu_pct)):
            cpu_pct = None
        remaining = self.retry_after_remaining()

        if pending <= 0:
            return ResourceSnapshot(
                available_ram_mb=ram_mb,
                cpu_percent=cpu_pct,
                retry_after_remaining_sec=remaining,
                recommended_concurrency=0,
                reason="no_pending_repos",
            )

        if remaining > 0.0:
            return ResourceSnapshot(
                available_ram_mb=ram_mb,
                cpu_percent=cpu_pct,
                retry_after_remaining_sec=remaining,
                recommended_concurrency=1,
                reason="rate_limit_backoff",
            )

        reasons: list[str] = []
        allowed = pending

        if ram_mb is not None:
            headroom_mb = max(0.0, float(ram_mb) - self.min_free_ram_mb)
            ram_budget = int(headroom_mb // self.ram_per_worker_mb)
            if ram_budget < 1:
                allowed = 1
                reasons.append("ram_floor_throttle")
            elif ram_budget < allowed:
                allowed = ram_budget
                reasons.append("ram_headroom")

        if cpu_pct is not None and float(cpu_pct) >= self.cpu_high_watermark_pct:
            allowed = 1
            reasons.append("cpu_high_watermark")

        recommended = max(1, min(pending, allowed))
        reason = "+".join(reasons) if reasons else "unconstrained_headroom"
        return ResourceSnapshot(
            available_ram_mb=ram_mb,
            cpu_percent=cpu_pct,
            retry_after_remaining_sec=remaining,
            recommended_concurrency=recommended,
            reason=reason,
        )

    def compute_concurrency(self, pending_repos: int) -> int:
        """Return concurrency strictly governed by live OS RAM/CPU/429 headroom."""
        return self.snapshot(pending_repos).recommended_concurrency


def _load_json_file(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_state_records(
    repo: Path,
    relative_candidates: Sequence[str],
    list_keys: Sequence[str],
) -> list[Mapping[str, Any]]:
    for rel in relative_candidates:
        data = _load_json_file(repo / rel)
        if data is None:
            continue
        if isinstance(data, list):
            return [item for item in data if isinstance(item, Mapping)]
        if isinstance(data, Mapping):
            for key in list_keys:
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, Mapping)]
    return []


def _parse_iso_age_hours(value: Any, *, now_ts: float | None = None) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now_ts if now_ts is not None else time.time()
    return max(0.0, (ref - dt.timestamp()) / 3600.0)


def _pr_id(record: Mapping[str, Any], index: int) -> Any:
    for key in ("number", "id", "pr_number"):
        if key in record and record[key] is not None:
            return record[key]
    return index + 1


def triage_repo_prs(
    repo_dir: Path | str,
    *,
    pr_records: Sequence[Mapping[str, Any]] | None = None,
    stale_hours: float = 24.0,
) -> dict[str, Any]:
    """Deterministically categorize repository PRs into actionable triage buckets."""
    repo = Path(repo_dir)
    records = (
        list(pr_records)
        if pr_records is not None
        else _load_state_records(
            repo,
            (".ops/pr_state.json", ".ops/fleet/pr_state.json"),
            ("prs", "items", "pull_requests"),
        )
    )

    merge_ready: list[dict[str, Any]] = []
    failing: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    draft: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    now_ts = time.time()
    stale_threshold = max(0.0, _require_finite_float(stale_hours, "stale_hours"))

    for idx, rec in enumerate(records):
        pr_num = _pr_id(rec, idx)
        title = str(rec.get("title", ""))
        entry = {"number": pr_num, "title": title}

        is_draft = bool(rec.get("draft", rec.get("is_draft", False)))
        checks_status = str(rec.get("checks_status", rec.get("ci_status", ""))).strip().lower()
        review_status = str(rec.get("review_status", rec.get("review_decision", ""))).strip().lower()
        mergeable = rec.get("mergeable")

        age_hours: float | None = None
        raw_age = rec.get("age_hours")
        if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool):
            candidate = float(raw_age)
            if math.isfinite(candidate):
                age_hours = candidate
        else:
            age_hours = _parse_iso_age_hours(rec.get("updated_at"), now_ts=now_ts)

        is_failing = checks_status in {"failure", "failed", "error", "timed_out"} or bool(
            rec.get("failing", False)
        )
        is_green = checks_status in {"success", "passing", "passed", "green"}
        is_approved = review_status in {"approved", "lgtm"}
        review_ok = is_approved or (not review_status and mergeable is True)
        is_merge_ready = bool(rec.get("merge_ready", False)) or (
            not is_draft and is_green and review_ok and mergeable is not False
        )
        is_stale = bool(rec.get("stale", False)) or (
            age_hours is not None and age_hours >= stale_threshold
        )

        if is_draft:
            draft.append(entry)
            actions.append({"number": pr_num, "bucket": "draft", "action": "keep_draft"})
        elif is_failing:
            failing.append(entry)
            actions.append({"number": pr_num, "bucket": "failing", "action": "trigger_ci_recovery"})
        elif is_merge_ready:
            merge_ready.append(entry)
            actions.append({"number": pr_num, "bucket": "merge_ready", "action": "enqueue_merge"})
        elif is_stale:
            stale.append(entry)
            actions.append({"number": pr_num, "bucket": "stale", "action": "ping_owner"})
        else:
            needs_review.append(entry)
            actions.append({"number": pr_num, "bucket": "needs_review", "action": "request_review"})

    return {
        "playbook": "pr_triage",
        "ok": True,
        "repo_dir": str(repo),
        "total_prs": len(records),
        "merge_ready": merge_ready,
        "failing": failing,
        "stale": stale,
        "draft": draft,
        "needs_review": needs_review,
        "actions": actions,
    }


def _is_transient_ci_failure(run: Mapping[str, Any]) -> bool:
    if run.get("transient") is True or run.get("flaky") is True:
        return True
    haystack = " ".join(
        str(run.get(key, ""))
        for key in ("error", "message", "summary", "log", "reason", "status_text")
    ).lower()
    return any(marker in haystack for marker in TRANSIENT_FAILURE_MARKERS)


def recover_repo_ci(
    repo_dir: Path | str,
    *,
    ci_runs: Sequence[Mapping[str, Any]] | None = None,
    max_retry_attempts: int = 3,
) -> dict[str, Any]:
    """Classify CI failures as transient vs deterministic and build a bounded retry plan."""
    repo = Path(repo_dir)
    runs = (
        list(ci_runs)
        if ci_runs is not None
        else _load_state_records(
            repo,
            (".ops/ci_state.json", ".ops/fleet/ci_state.json"),
            ("runs", "ci_runs", "jobs", "items"),
        )
    )
    max_attempts = max(1, int(max_retry_attempts))

    transient_failures: list[dict[str, Any]] = []
    deterministic_failures: list[dict[str, Any]] = []
    remediation_plan: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []

    for idx, run in enumerate(runs):
        run_id = run.get("id", run.get("run_id", idx + 1))
        name = str(run.get("name", run.get("workflow", f"run-{run_id}")))
        conclusion = str(run.get("conclusion", run.get("status", ""))).strip().lower()
        if conclusion in {"success", "passed", "passing", "green", "skipped", "cancelled"}:
            continue

        attempts = int(run.get("attempts", run.get("attempt", 1)) or 1)
        item = {
            "id": run_id,
            "name": name,
            "attempts": attempts,
            "conclusion": conclusion or "failure",
        }

        if _is_transient_ci_failure(run):
            transient_failures.append(item)
            if attempts < max_attempts:
                remediation_plan.append(
                    {
                        "id": run_id,
                        "name": name,
                        "action": "retry",
                        "attempt": attempts + 1,
                        "max_attempts": max_attempts,
                    }
                )
            else:
                escalations.append(
                    {
                        "id": run_id,
                        "name": name,
                        "reason": "retries_exhausted",
                        "attempts": attempts,
                        "max_attempts": max_attempts,
                    }
                )
        else:
            deterministic_failures.append(item)
            escalations.append(
                {
                    "id": run_id,
                    "name": name,
                    "reason": "deterministic_failure",
                    "attempts": attempts,
                }
            )

    return {
        "playbook": "ci_recovery",
        "ok": True,
        "repo_dir": str(repo),
        "transient_failures": transient_failures,
        "deterministic_failures": deterministic_failures,
        "remediation_plan": remediation_plan,
        "escalations": escalations,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def converge_repo_upgrade(
    repo_dir: Path | str,
    *,
    target_version: str | None = None,
    expected_sha256: str | None = None,
    wheel_path: Path | str | None = None,
) -> dict[str, Any]:
    """Verify repository version and wheel SHA-256 convergence with rollback safety."""
    repo = Path(repo_dir)
    state_raw = _load_json_file(repo / ".ops" / "upgrade_state.json")
    state = state_raw if isinstance(state_raw, Mapping) else {}

    previous_version = state.get("previous_version")
    current_version = state.get("current_version")
    resolved_target = target_version if target_version is not None else state.get("target_version")
    resolved_expected = (
        expected_sha256.strip().lower()
        if isinstance(expected_sha256, str) and expected_sha256.strip()
        else (
            str(state["expected_sha256"]).strip().lower()
            if state.get("expected_sha256")
            else None
        )
    )

    actual_sha256: str | None = None
    if wheel_path is not None:
        wp = Path(wheel_path)
        if wp.is_file():
            actual_sha256 = _sha256_file(wp)
    if actual_sha256 is None and state.get("actual_sha256"):
        actual_sha256 = str(state["actual_sha256"]).strip().lower()

    sha256_verified: bool | None = None
    if resolved_expected is not None and actual_sha256 is not None:
        sha256_verified = actual_sha256 == resolved_expected

    if sha256_verified is False:
        status = "rollback_required"
        ok = False
    elif resolved_target is None:
        status = "no_target"
        ok = True
    elif current_version == resolved_target and sha256_verified is not False:
        status = "converged"
        ok = True
    else:
        status = "upgrade_required"
        ok = True

    return {
        "playbook": "upgrade_convergence",
        "ok": ok,
        "status": status,
        "previous_version": previous_version,
        "current_version": current_version,
        "target_version": resolved_target,
        "expected_sha256": resolved_expected,
        "actual_sha256": actual_sha256,
        "sha256_verified": sha256_verified,
        "rollback_safe": True,
        "repo_dir": str(repo),
    }


def _discover_preserved_worktrees(repo: Path) -> list[str]:
    """List active worktrees under ``.git/worktrees`` and ``worktrees`` without modifying them."""
    preserved: list[str] = []
    for base in (repo / ".git" / "worktrees", repo / "worktrees"):
        if base.is_dir():
            try:
                for entry in sorted(base.iterdir()):
                    preserved.append(str(entry))
            except OSError:
                continue
    return preserved


def heal_repo_stale_locks(
    repo_dir: Path | str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reclaim dead/corrupt PID lockfiles under ``<repo>/.ops/`` while preserving live locks and worktrees."""
    repo = Path(repo_dir)
    ops_dir = repo / ".ops"
    preserved_worktrees = _discover_preserved_worktrees(repo)
    preserved_locks: list[str] = []
    reclaimed_locks: list[str] = []
    stale_candidates: list[str] = []
    inspected: list[dict[str, Any]] = []

    lock_paths: list[Path] = []
    if ops_dir.is_dir():
        for pattern in ("*.pid", "*.pid.json"):
            lock_paths.extend(ops_dir.rglob(pattern))
    seen: set[Path] = set()
    unique_locks: list[Path] = []
    for lp in sorted(lock_paths):
        resolved = lp.resolve() if lp.exists() else lp
        if resolved not in seen:
            seen.add(resolved)
            unique_locks.append(lp)

    for lock_path in unique_locks:
        inspection = inspect_pid_lock(lock_path, pid_alive_fn=is_pid_alive)
        inspected.append(inspection.to_dict())
        if inspection.is_active:
            preserved_locks.append(str(lock_path))
        elif inspection.is_stale:
            stale_candidates.append(str(lock_path))
            if not dry_run:
                receipt = reclaim_stale_lockfile(lock_path, pid_alive_fn=is_pid_alive)
                if receipt.get("reclaimed"):
                    reclaimed_locks.append(str(lock_path))
                else:
                    preserved_locks.append(str(lock_path))
        else:
            preserved_locks.append(str(lock_path))

    return {
        "playbook": "stale_lock_healing",
        "ok": True,
        "repo_dir": str(repo),
        "dry_run": bool(dry_run),
        "reclaimed_locks": reclaimed_locks,
        "stale_candidates": stale_candidates,
        "preserved_locks": preserved_locks,
        "preserved_worktrees": preserved_worktrees,
        "inspected": inspected,
    }


def run_repo_playbooks(
    repo_dir: Path | str,
    *,
    playbooks: Sequence[str] | None = None,
    dry_run: bool = False,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute selected playbooks on a single repository with per-playbook fault isolation."""
    repo_str = str(repo_dir).strip()
    if not repo_str:
        raise ValueError("repo_dir must be a non-empty path")
    repo = Path(repo_str)
    selected = tuple(playbooks) if playbooks is not None else PLAYBOOK_NAMES
    seen_playbooks: set[str] = set()
    duplicates: list[str] = []
    for pb in selected:
        if pb in seen_playbooks and pb not in duplicates:
            duplicates.append(pb)
        seen_playbooks.add(pb)
    if duplicates:
        raise ValueError(f"Duplicate playbooks requested: {', '.join(duplicates)}")
    ctx = dict(context) if context is not None else {}

    if "playbook_spec" in ctx and ctx["playbook_spec"] is not None:
        playbook_spec = ctx["playbook_spec"]
        if not isinstance(playbook_spec, Mapping):
            return {
                "ok": False,
                "repo_dir": str(repo),
                "playbooks_requested": list(selected),
                "results": {},
                "errors": {"playbook_spec": "playbook_spec must be a mapping"},
            }
        spec_repo = playbook_spec.get("repo_dir") or playbook_spec.get("repo_root")
        if isinstance(spec_repo, (str, Path)) and str(spec_repo).strip():
            norm = os.path.normcase if os.name == "nt" else (lambda p: p)
            target_norm = norm(str(repo.expanduser().resolve()))
            spec_norm = norm(str(Path(spec_repo).expanduser().resolve()))
            if spec_norm != target_norm:
                return {
                    "ok": False,
                    "repo_dir": str(repo),
                    "playbooks_requested": list(selected),
                    "results": {},
                    "errors": {
                        "playbook_spec": (
                            f"cross-repo playbook_spec rejected: bound to {spec_repo!s}, "
                            f"target is {repo!s}"
                        )
                    },
                }
        lint_receipt = _lint_playbook_spec(playbook_spec)
        if not lint_receipt.get("valid"):
            return {
                "ok": False,
                "repo_dir": str(repo),
                "playbooks_requested": list(selected),
                "results": {},
                "errors": {"playbook_spec": "; ".join(lint_receipt.get("errors", []))},
                "playbook_lint": lint_receipt,
            }

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for name in selected:
        try:
            if name == "pr_triage":
                results[name] = triage_repo_prs(
                    repo,
                    pr_records=ctx.get("pr_records"),
                    stale_hours=float(ctx.get("stale_hours", 24.0)),
                )
            elif name == "ci_recovery":
                results[name] = recover_repo_ci(
                    repo,
                    ci_runs=ctx.get("ci_runs"),
                    max_retry_attempts=int(ctx.get("max_retry_attempts", 3)),
                )
            elif name == "upgrade_convergence":
                results[name] = converge_repo_upgrade(
                    repo,
                    target_version=ctx.get("target_version"),
                    expected_sha256=ctx.get("expected_sha256"),
                    wheel_path=ctx.get("wheel_path"),
                )
            elif name == "stale_lock_healing":
                results[name] = heal_repo_stale_locks(repo, dry_run=dry_run)
            else:
                raise ValueError(f"Unknown playbook: {name}")
        except Exception as exc:  # noqa: BLE001 - per-playbook fault isolation
            errors[name] = f"{type(exc).__name__}: {exc}"

    ok = len(errors) == 0 and all(
        bool(item.get("ok", True)) for item in results.values() if isinstance(item, Mapping)
    )
    return {
        "ok": ok,
        "repo_dir": str(repo),
        "playbooks_requested": list(selected),
        "results": results,
        "errors": errors,
    }


def _normalize_repo_entry(entry: Path | str | Mapping[str, Any]) -> tuple[Path, dict[str, Any]]:
    if isinstance(entry, Mapping):
        raw_dir = str(entry.get("repo_dir", entry.get("path", ""))).strip()
        if not raw_dir:
            raise ValueError("repo entry mapping must include a non-empty 'repo_dir' or 'path'")
        repo = Path(raw_dir)
        ctx = {k: v for k, v in entry.items() if k not in {"repo_dir", "path"}}
        return repo, ctx
    raw_dir = str(entry).strip()
    if not raw_dir:
        raise ValueError("repo entry must be a non-empty path")
    return Path(raw_dir), {}


def run_fleet_playbooks(
    repos: Sequence[Path | str | Mapping[str, Any]],
    *,
    playbooks: Sequence[str] | None = None,
    dry_run: bool = False,
    governor: FleetConcurrencyGovernor | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> dict[str, Any]:
    """Execute self-healing playbooks across N enrolled repos with resource-governed concurrency."""
    gov = governor or FleetConcurrencyGovernor()
    sleeper = sleep_fn or time.sleep

    wait_sec = gov.retry_after_remaining()
    if wait_sec > 0.0:
        sleeper(wait_sec)

    snap = gov.snapshot(len(repos))
    concurrency = gov.compute_concurrency(len(repos))

    def _run_one(entry: Path | str | Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str] | None]:
        repo_path, ctx = _normalize_repo_entry(entry)
        try:
            receipt = run_repo_playbooks(
                repo_path,
                playbooks=playbooks,
                dry_run=dry_run,
                context=ctx,
            )
            return receipt, None
        except Exception as exc:  # noqa: BLE001 - per-repo fault isolation
            err = {"repo_dir": str(repo_path), "error": f"{type(exc).__name__}: {exc}"}
            return {"ok": False, "repo_dir": str(repo_path), "results": {}, "errors": {"repo": err["error"]}}, err

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    if concurrency > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            for receipt, err in executor.map(_run_one, repos):
                results.append(receipt)
                if err is not None:
                    errors.append(err)
    else:
        for entry in repos:
            receipt, err = _run_one(entry)
            results.append(receipt)
            if err is not None:
                errors.append(err)

    all_ok = len(errors) == 0 and all(bool(r.get("ok", False)) for r in results)
    backpressure_active = wait_sec > 0.0 or snap.reason not in {
        "unconstrained_headroom",
        "no_pending_repos",
    }
    return {
        "ok": all_ok,
        "repo_count": len(repos),
        "concurrency_used": concurrency,
        "backpressure_active": backpressure_active,
        "resource_snapshot": snap.to_dict(),
        "rate_limit_wait_sec": wait_sec,
        "results": results,
        "errors": errors,
    }
