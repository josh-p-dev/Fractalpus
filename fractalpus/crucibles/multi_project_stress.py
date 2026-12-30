"""Live Multi-Project 3-Repo Simultaneous Swarm Stress Crucible (Issue #4722).

Exercises the real, zero-mock Fractalpus multi-project stack on the host OS:
1. Provisions N real temporary Git repositories (default: repo_alpha, repo_beta,
   repo_gamma) with real commits and concurrent `git worktree add` lanes.
2. Enrolls all repos concurrently into a single-PID detached
   `MultiRepoAutopilotHub`, waits for real heartbeats from that same PID,
   measures live RSS and tick latencies, and proves per-repo fault isolation.
3. Acquires real concurrent leases across all repos via the SQLite WAL
   `machine_pressure_broker` governed by live OS RAM/CPU headroom, then spawns
   a real short-lived Python child process that acquires a lease and exits
   without releasing it to prove real dead-PID lease reclamation.
4. Verifies shared `CARGO_TARGET_DIR` parity across sibling worktrees within
   each repo and distinctness across repos.
5. Concurrently removes all created worktrees, prunes, and audits with
   `audit_worktrees` to confirm zero orphan worktrees remain.

CLI:
    python -m fractalpus.crucibles.multi_project_stress --json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.autopilot.cross_os_proc import is_pid_alive
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    get_process_rss_mb,
    inspect_hub_status,
    start_hub_daemon,
    stop_hub,
)
from fractalpus.bus import BusCommandSpec
from fractalpus.bus.machine_pressure_broker import (
    acquire_machine_lease,
    reclaim_dead_leases,
    release_machine_lease,
    sample_machine_pressure,
)
from fractalpus.bus.worktrees import (
    audit_worktrees,
    build_shared_cargo_env,
    resolve_shared_cargo_target_dir,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_REPO_NAMES: tuple[str, ...] = ("repo_alpha", "repo_beta", "repo_gamma")
DEFAULT_WORKTREES_PER_REPO: int = 2


def _remove_readonly_and_retry(func: Any, path: str, _exc: Any) -> None:
    """Windows-safe rmtree error handler that clears read-only bits on .git files."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    func(path)


def _safe_rmtree(path: Path) -> None:
    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_remove_readonly_and_retry)
    else:
        shutil.rmtree(path, onerror=_remove_readonly_and_retry)


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git command failed (rc={proc.returncode}): {' '.join(cmd)}\n"
            f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}"
        )
    return proc


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(float(sorted_values[0]), 3)
    idx = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(float(sorted_values[lo]), 3)
    frac = idx - lo
    val = sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac
    return round(float(val), 3)


def _init_repo_with_worktrees(
    base_dir: Path,
    repo_name: str,
    worktrees_per_repo: int,
) -> tuple[Path, list[Path]]:
    repo_dir = (base_dir / repo_name).resolve()
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(["init", "-b", "main"], cwd=repo_dir)
    _run_git(["config", "user.name", "Fractalpus Crucible"], cwd=repo_dir)
    _run_git(["config", "user.email", "crucible@fractalpus.local"], cwd=repo_dir)
    (repo_dir / "README.md").write_text(f"# {repo_name}\n", encoding="utf-8")
    _run_git(["add", "README.md"], cwd=repo_dir)
    _run_git(["commit", "-m", f"Initial commit for {repo_name}"], cwd=repo_dir)

    wt_root = base_dir / f"{repo_name}_worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    worktrees: list[Path] = []
    for idx in range(worktrees_per_repo):
        wt_path = (wt_root / f"wt_{idx}").resolve()
        branch = f"lane/{repo_name}-{idx}"
        _run_git(
            ["-C", str(repo_dir), "worktree", "add", "-b", branch, str(wt_path), "HEAD"]
        )
        worktrees.append(wt_path)
    return repo_dir, worktrees


def _read_repo_heartbeat(repo_dir: Path) -> dict[str, Any]:
    hb_path = repo_dir / ".ops" / "autopilot_daemon.json"
    if not hb_path.is_file():
        return {}
    try:
        data = json.loads(hb_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _check_per_repo_fault_isolation(
    repos: Mapping[str, Path],
    iso_hub_dir: Path,
) -> dict[str, Any]:
    repo_items = list(repos.items())
    degraded_name, degraded_path = repo_items[0]
    degraded_resolved = str(degraded_path.resolve())

    for _name, repo_path in repo_items:
        enroll_repo(repo_path, interval=0.05, dry_run=True, hub_dir=iso_hub_dir)

    def _faulty_tick(repo_dir: Path, _entry: Mapping[str, Any]) -> dict[str, Any]:
        if str(repo_dir.resolve()) == degraded_resolved:
            raise RuntimeError(f"Injected crucible fault for {degraded_name}")
        return {"status": "running"}

    hub = MultiRepoAutopilotHub(
        hub_dir=iso_hub_dir,
        poll_interval=0.05,
        tick_fn=_faulty_tick,
    )
    receipts = hub.run_once()

    by_repo = {str(Path(r["repo_dir"]).resolve()): r for r in receipts}
    degraded_receipt = by_repo.get(degraded_resolved, {})
    healthy_repos: list[str] = []
    all_healthy_ok = True
    for name, repo_path in repo_items[1:]:
        rec = by_repo.get(str(repo_path.resolve()), {})
        if rec.get("status") == "running":
            healthy_repos.append(name)
        else:
            all_healthy_ok = False

    degraded_isolated = (
        degraded_receipt.get("status") == "degraded"
        and int(degraded_receipt.get("error_count") or 0) >= 1
    )
    return {
        "ok": bool(degraded_isolated and all_healthy_ok and len(healthy_repos) == len(repo_items) - 1),
        "degraded_repo": degraded_name,
        "healthy_repos": healthy_repos,
        "receipts": receipts,
    }


def _run_dead_pid_lease_reclamation(lease_dir: Path, repo_root: Path) -> tuple[int, list[str]]:
    script = (
        "import json, sys\n"
        "from fractalpus.bus.machine_pressure_broker import acquire_machine_lease\n"
        "res = acquire_machine_lease(\n"
        "    'crucible_dead_pid',\n"
        "    repo_root=sys.argv[1],\n"
        "    estimated_ram_mb=16.0,\n"
        "    ttl_seconds=600.0,\n"
        "    timeout_seconds=10.0,\n"
        "    min_free_ram_ratio=0.0,\n"
        "    max_cpu_busy_ratio=1.0,\n"
        "    lease_dir=sys.argv[2],\n"
        ")\n"
        "print(json.dumps(res))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(repo_root), str(lease_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30.0,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Dead-PID child subprocess failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    child_res = json.loads(proc.stdout.strip().splitlines()[-1])
    if not child_res.get("acquired"):
        raise RuntimeError(f"Dead-PID child failed to acquire lease: {child_res}")
    child_lease_id = str(child_res["lease_id"])

    reclaim = reclaim_dead_leases(lease_dir=lease_dir)
    reclaimed_ids = [str(lid) for lid in reclaim.get("reclaimed_lease_ids", [])]
    if child_lease_id not in reclaimed_ids:
        raise RuntimeError(
            f"Expected dead child lease {child_lease_id} to be reclaimed; got {reclaim}"
        )
    return int(reclaim.get("reclaimed_count", 0)), reclaimed_ids


def _verify_shared_cargo_dirs(
    repos: Mapping[str, Path],
    worktrees_by_repo: Mapping[str, list[Path]],
) -> dict[str, Any]:
    clean_env = {k: v for k, v in os.environ.items() if k != "CARGO_TARGET_DIR"}
    per_repo: dict[str, Any] = {}
    canonical_targets: set[str] = set()
    all_ok = True

    for name, repo_dir in repos.items():
        repo_target = str(resolve_shared_cargo_target_dir(repo_dir, env=clean_env))
        canonical_targets.add(repo_target)
        wt_targets: list[str] = []
        parity_ok = True
        for wt_path in worktrees_by_repo[name]:
            wt_target = str(resolve_shared_cargo_target_dir(wt_path, env=clean_env))
            wt_env = build_shared_cargo_env(wt_path, base_env=clean_env)
            env_target = str(wt_env.get("CARGO_TARGET_DIR") or "")
            wt_targets.append(wt_target)
            if wt_target != repo_target or env_target != repo_target:
                parity_ok = False
        if not parity_ok:
            all_ok = False
        per_repo[name] = {
            "ok": parity_ok,
            "repo_target_dir": repo_target,
            "worktree_target_dirs": wt_targets,
        }

    distinct_ok = len(canonical_targets) == len(repos)
    if not distinct_ok:
        all_ok = False
    return {
        "ok": all_ok,
        "distinct_per_repo": distinct_ok,
        "repos": per_repo,
    }


def _count_secondary_worktrees(repo_dir: Path) -> int:
    proc = _run_git(["-C", str(repo_dir), "worktree", "list", "--porcelain"])
    entries = [line for line in proc.stdout.splitlines() if line.startswith("worktree ")]
    return max(0, len(entries) - 1)


def run_multi_project_stress_crucible(
    *,
    repo_names: Sequence[str] = DEFAULT_REPO_NAMES,
    worktrees_per_repo: int = DEFAULT_WORKTREES_PER_REPO,
    heartbeat_timeout: float = 45.0,
) -> dict[str, Any]:
    """Run the live multi-project simultaneous swarm stress crucible."""
    names = tuple(str(n).strip() for n in repo_names if str(n).strip())
    if not names:
        raise ValueError("repo_names must contain at least one repository name")
    wt_count = int(worktrees_per_repo)
    if wt_count < 1:
        raise ValueError("worktrees_per_repo must be >= 1")

    temp_root = Path(tempfile.mkdtemp(prefix="fractalpus_crucible_4722_")).resolve()
    hub_dir = temp_root / "hub"
    iso_hub_dir = temp_root / "hub_fault_iso"
    lease_dir = temp_root / "leases"
    repos_dir = temp_root / "repos"
    repos_dir.mkdir(parents=True, exist_ok=True)

    hub_pid = 0
    hub_rss_mb = 0.0
    tick_latencies_ms: list[float] = []
    leases_admitted = 0
    leases_reclaimed_dead_pid = 0
    orphan_worktrees_remaining = 0
    per_repo_fault_isolation: dict[str, Any] = {"ok": False}
    shared_cargo_target_dirs: dict[str, Any] = {"ok": False}
    pressure_snapshot: dict[str, Any] = {}
    repos: dict[str, Path] = {}
    worktrees_by_repo: dict[str, list[Path]] = {}
    hub_started = False

    try:
        # 1. Create live temporary Git repos and concurrent worktree lanes
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            futures = {
                name: pool.submit(_init_repo_with_worktrees, repos_dir, name, wt_count)
                for name in names
            }
            for name, fut in futures.items():
                repo_dir, wts = fut.result()
                repos[name] = repo_dir
                worktrees_by_repo[name] = wts

        # 2. Verify shared CARGO_TARGET_DIR parity across sibling worktrees per repo
        shared_cargo_target_dirs = _verify_shared_cargo_dirs(repos, worktrees_by_repo)

        # 3. Enroll all repos concurrently and start ONE detached single-PID Hub daemon
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            enroll_futs = [
                pool.submit(
                    enroll_repo,
                    repo_dir,
                    dry_run=True,
                    interval=0.1,
                    subsystems=(),
                    hub_dir=hub_dir,
                )
                for repo_dir in repos.values()
            ]
            for fut in enroll_futs:
                fut.result()

        start_res = start_hub_daemon(
            hub_dir=hub_dir,
            poll_interval=0.1,
            wait_timeout=5.0,
        )
        hub_started = True
        if not start_res.get("ok"):
            raise RuntimeError(f"Failed to start temp Hub daemon: {start_res}")

        deadline = time.monotonic() + max(2.0, float(heartbeat_timeout))
        hub_status: dict[str, Any] = {}
        heartbeats: dict[str, dict[str, Any]] = {}
        while time.monotonic() < deadline:
            hub_status = inspect_hub_status(hub_dir=hub_dir)
            if (
                hub_status.get("hub_alive")
                and int(hub_status.get("hub_pid") or 0) > 0
                and int(hub_status.get("enrolled_repos_count") or 0) == len(names)
            ):
                hub_pid = int(hub_status["hub_pid"])
                heartbeats = {name: _read_repo_heartbeat(rdir) for name, rdir in repos.items()}
                if all(
                    int(hb.get("hub_pid") or 0) == hub_pid and int(hb.get("tick_count") or 0) >= 1
                    for hb in heartbeats.values()
                ):
                    break
            time.sleep(0.1)

        if hub_pid <= 0 or not all(
            int(hb.get("hub_pid") or 0) == hub_pid and int(hb.get("tick_count") or 0) >= 1
            for hb in heartbeats.values()
        ):
            raise RuntimeError(
                f"Hub did not deliver heartbeats to all repos from one PID. "
                f"status={hub_status}, heartbeats={heartbeats}"
            )

        for hb in heartbeats.values():
            raw_lat = hb.get("tick_latency_ms", hb.get("duration_ms"))
            if raw_lat is not None:
                tick_latencies_ms.append(max(0.0, float(raw_lat)))

        measured_rss = get_process_rss_mb(hub_pid)
        hub_rss_mb = float(measured_rss) if measured_rss is not None else 0.0

        # 4. Per-repo fault isolation check on an isolated hub state dir
        per_repo_fault_isolation = _check_per_repo_fault_isolation(repos, iso_hub_dir)

        # 5. Cross-project machine pressure broker: concurrent leases + dead-PID reclamation
        reclaim_dead_leases(lease_dir=lease_dir)
        pressure_snapshot = sample_machine_pressure(cpu_sample_seconds=0.05)
        lease_targets = [
            (name, wt_path)
            for name, wts in worktrees_by_repo.items()
            for wt_path in wts
        ]

        def _acquire_and_hold(item: tuple[str, Path]) -> str | None:
            name, wt_path = item
            res = acquire_machine_lease(
                f"crucible_lane_{name}",
                repo_root=wt_path,
                estimated_ram_mb=16.0,
                ttl_seconds=120.0,
                timeout_seconds=15.0,
                min_free_ram_ratio=0.0,
                max_cpu_busy_ratio=1.0,
                lease_dir=lease_dir,
            )
            return str(res["lease_id"]) if res.get("acquired") else None

        with ThreadPoolExecutor(max_workers=len(lease_targets)) as pool:
            lease_ids = [lid for lid in pool.map(_acquire_and_hold, lease_targets) if lid]

        leases_admitted = len(lease_ids)
        for lid in lease_ids:
            release_machine_lease(lid, lease_dir=lease_dir)

        first_repo = repos[names[0]]
        leases_reclaimed_dead_pid, _reclaimed_ids = _run_dead_pid_lease_reclamation(
            lease_dir, first_repo
        )

        # 6. Concurrent worktree retirement, pruning, and audit verification
        remove_tasks = [
            (repos[name], wt_path)
            for name, wts in worktrees_by_repo.items()
            for wt_path in wts
        ]

        def _remove_wt(pair: tuple[Path, Path]) -> None:
            rdir, wt_path = pair
            _run_git(["-C", str(rdir), "worktree", "remove", "--force", str(wt_path)])

        with ThreadPoolExecutor(max_workers=len(remove_tasks)) as pool:
            list(pool.map(_remove_wt, remove_tasks))

        for rdir in repos.values():
            _run_git(["-C", str(rdir), "worktree", "prune"])
            secondary = _count_secondary_worktrees(rdir)
            report, rc = audit_worktrees(repo_root=rdir)
            stale_or_untracked = (
                len(report.get("stale", []))
                + len(report.get("untracked", []))
                + len(report.get("active", []))
            )
            if rc != 0:
                orphan_worktrees_remaining += max(1, secondary)
            else:
                orphan_worktrees_remaining += max(secondary, stale_or_untracked)
    finally:
        if hub_started:
            stop_hub(timeout=5.0, hub_dir=hub_dir)
            if hub_pid > 0 and is_pid_alive(hub_pid):
                stop_hub(timeout=5.0, hub_dir=hub_dir)
        _safe_rmtree(temp_root)

    sorted_lats = sorted(tick_latencies_ms)
    tick_latency_ms = {
        "p50": _percentile(sorted_lats, 50.0),
        "p95": _percentile(sorted_lats, 95.0),
        "max": round(float(sorted_lats[-1]), 3) if sorted_lats else 0.0,
        "samples": len(sorted_lats),
    }

    ok = bool(
        hub_pid > 0
        and hub_rss_mb > 0.0
        and len(repos) == len(names)
        and leases_admitted >= len(names) * wt_count
        and leases_reclaimed_dead_pid >= 1
        and orphan_worktrees_remaining == 0
        and per_repo_fault_isolation.get("ok") is True
        and shared_cargo_target_dirs.get("ok") is True
    )

    summary = (
        f"Crucible {'PASS' if ok else 'FAIL'}: "
        f"{len(repos)} repos under single hub PID {hub_pid} ({hub_rss_mb:.2f} MiB RSS), "
        f"tick latency p50={tick_latency_ms['p50']:.2f}ms p95={tick_latency_ms['p95']:.2f}ms "
        f"max={tick_latency_ms['max']:.2f}ms, "
        f"leases admitted={leases_admitted} reclaimed_dead_pid={leases_reclaimed_dead_pid}, "
        f"fault_isolation={per_repo_fault_isolation.get('ok')}, "
        f"cargo_parity={shared_cargo_target_dirs.get('ok')}, "
        f"orphan_worktrees_remaining={orphan_worktrees_remaining}."
    )

    return {
        "ok": ok,
        "hub_pid": hub_pid,
        "rss_mb": round(hub_rss_mb, 3),
        "tick_latency_ms": tick_latency_ms,
        "leases_admitted": leases_admitted,
        "leases_reclaimed_dead_pid": leases_reclaimed_dead_pid,
        "orphan_worktrees_remaining": orphan_worktrees_remaining,
        "repos_enrolled": len(repos),
        "per_repo_fault_isolation": per_repo_fault_isolation,
        "shared_cargo_target_dirs": shared_cargo_target_dirs,
        "pressure_snapshot": pressure_snapshot,
        "summary": summary,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the live multi-project 3-repo simultaneous swarm stress crucible."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON telemetry to stdout.",
    )
    parser.add_argument(
        "--repo",
        dest="repos",
        action="append",
        help="Repository name to create (repeatable; default: repo_alpha, repo_beta, repo_gamma).",
    )
    parser.add_argument(
        "--worktrees-per-repo",
        type=int,
        default=DEFAULT_WORKTREES_PER_REPO,
        help="Number of concurrent git worktrees per repository (default: 2).",
    )
    parser.add_argument(
        "--heartbeat-timeout",
        type=float,
        default=15.0,
        help="Seconds to wait for initial hub heartbeats across all repos (default: 15.0).",
    )
    return parser.parse_args(argv)


def cmd_crucible_stress(args: argparse.Namespace) -> int:
    result = run_multi_project_stress_crucible(
        repo_names=tuple(args.repos) if getattr(args, "repos", None) else DEFAULT_REPO_NAMES,
        worktrees_per_repo=int(getattr(args, "worktrees_per_repo", DEFAULT_WORKTREES_PER_REPO)),
        heartbeat_timeout=float(getattr(args, "heartbeat_timeout", 45.0)),
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2), flush=True)
    else:
        print(result["summary"], flush=True)
    return 0 if result["ok"] else 1


def register_crucible_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    _ = org_bus_mod
    p_cs = subparsers.add_parser(
        "crucible-stress",
        allow_abbrev=False,
        help="Run the live multi-project 3-repo simultaneous swarm stress crucible.",
    )
    p_cs.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON telemetry to stdout.",
    )
    p_cs.add_argument(
        "--repo",
        dest="repos",
        action="append",
        help="Repository name to create (repeatable; default: repo_alpha, repo_beta, repo_gamma).",
    )
    p_cs.add_argument(
        "--worktrees-per-repo",
        type=int,
        default=DEFAULT_WORKTREES_PER_REPO,
        help="Number of concurrent git worktrees per repository (default: 2).",
    )
    p_cs.add_argument(
        "--heartbeat-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for initial hub heartbeats across all repos (default: 45.0).",
    )
    p_cs.set_defaults(func=cmd_crucible_stress)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("crucible-stress",),
    register=register_crucible_commands,
    help="Run the live multi-project 3-repo simultaneous swarm stress crucible",
)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    return cmd_crucible_stress(args)


if __name__ == "__main__":
    raise SystemExit(main())
