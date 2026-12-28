"""Real Windows 50-spawn benchmark for local BusDaemon + warm git worktree pool (#3845)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlparse

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.bus import daemon as daemon_mod  # noqa: E402
from fractalpus.bus import fast_spawn as fast_spawn_mod  # noqa: E402
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs  # noqa: E402


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )


def _create_temp_git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "bench@example.com")
    _run_git(repo, "config", "user.name", "Fractalpus Bench")
    (repo / "README.md").write_text("# bench_fast_spawn_50\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")
    return repo


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 3)


def _probe_live_rpc() -> dict[str, Any]:
    """Honestly probe configured Antigravity LanguageServer RPC endpoint if present."""
    rpc_url = os.environ.get("ANTIGRAVITY_RPC_URL", "").strip()
    ls_port = os.environ.get("ANTIGRAVITY_LS_PORT", "").strip()

    host = ""
    port = 0
    if rpc_url:
        parsed = urlparse(rpc_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    elif ls_port.isdigit():
        host = "127.0.0.1"
        port = int(ls_port)

    if not host or port <= 0:
        return {
            "live_rpc_probed": False,
            "live_rpc_reason": (
                "No configured Antigravity LanguageServer RPC endpoint "
                "(ANTIGRAVITY_RPC_URL / ANTIGRAVITY_LS_PORT unset); "
                "local IPC benchmark is NOT conflated with remote RPC."
            ),
        }

    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=1.5):
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "live_rpc_probed": True,
            "live_rpc_target": f"{host}:{port}",
            "live_rpc_tcp_connect_ms": latency_ms,
        }
    except OSError as exc:
        return {
            "live_rpc_probed": False,
            "live_rpc_reason": f"Configured endpoint {host}:{port} unreachable: {exc}",
        }


def run_benchmark() -> dict[str, Any]:
    """Run 50 real spawns (30 sequential + 20 parallel across 4 waves of 5)."""
    with tempfile.TemporaryDirectory(prefix="fp_bench_fast_spawn_") as tmp:
        root = Path(tmp)
        repo = _create_temp_git_repo(root)
        state_path = root / "runtime" / "bus_daemon.json"
        pool_root = root / "runtime" / "warm_pool"

        daemon = daemon_mod.BusDaemon(
            repo_root=repo,
            state_path=state_path,
            port=0,
            pool_root=pool_root,
            target_warm_size=50,
        )
        receipts: list[fast_spawn_mod.FastSpawnReceipt] = []
        async_completed = 0
        try:
            daemon.start()
            daemon_mod.send_daemon_request(
                "warm_pool",
                {"count": 50, "wait": True},
                state_path=state_path,
                timeout_s=120.0,
            )

            def _spawn_one(idx: int) -> fast_spawn_mod.FastSpawnReceipt:
                return fast_spawn_mod.fast_spawn(
                    slot=f"bench-{idx:02d}",
                    title=f"Bench Spawn {idx}",
                    prompt="bench_fast_spawn_50",
                    repo_root=repo,
                    use_daemon=True,
                    state_path=state_path,
                    timeout_s=15.0,
                )

            # 30 sequential spawns.
            for i in range(30):
                receipts.append(_spawn_one(i))

            # 20 parallel spawns across 4 waves of 5.
            for wave in range(4):
                indices = [30 + wave * 5 + j for j in range(5)]
                with ThreadPoolExecutor(max_workers=5) as executor:
                    wave_receipts = list(executor.map(_spawn_one, indices))
                receipts.extend(wave_receipts)

            # Check daemon async enrichment queue completion.
            status_resp = daemon_mod.send_daemon_request(
                "status",
                state_path=state_path,
                timeout_s=10.0,
            )
            if status_resp.get("ok"):
                async_completed = int(
                    status_resp.get("async_queue", {}).get("completed", 0)
                )
        finally:
            for r in receipts:
                try:
                    daemon_mod.send_daemon_request(
                        "release_slot",
                        {
                            "worktree_path": r.worktree_path,
                            "conversation_id": r.conversation_id,
                        },
                        state_path=state_path,
                        timeout_s=10.0,
                    )
                except Exception:
                    pass
            daemon.stop()

    wall_times = [r.total_wall_ms for r in receipts]
    p50 = _percentile(wall_times, 50.0)
    p95 = _percentile(wall_times, 95.0)
    p99 = _percentile(wall_times, 99.0)
    max_wall = round(max(wall_times), 3) if wall_times else 0.0
    cold_start_ms = round(max((r.cold_start_ms for r in receipts), default=0.0), 3)
    daemon_hit_count = sum(1 for r in receipts if r.daemon_hit)
    worktree_pool_hit_count = sum(1 for r in receipts if r.worktree_pool_hit)

    result: dict[str, Any] = {
        "total_spawns": len(receipts),
        "sequential_spawns": 30,
        "parallel_spawns": 20,
        "parallel_waves": 4,
        "parallel_wave_size": 5,
        "p50_wall_ms": p50,
        "p95_wall_ms": p95,
        "p99_wall_ms": p99,
        "max_wall_ms": max_wall,
        "cold_start_ms": cold_start_ms,
        "daemon_hit_count": daemon_hit_count,
        "worktree_pool_hit_count": worktree_pool_hit_count,
        "async_enrichment_completed": async_completed,
        "passed": p95 < 3000.0 and len(receipts) == 50,
        **_probe_live_rpc(),
    }
    return result


def main() -> int:
    result = run_benchmark()
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
