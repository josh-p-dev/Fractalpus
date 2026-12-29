"""Real unmocked 50-spawn live Antigravity RPC benchmark CLI (Epic #3921 / Issue #3948).

Supports two modes:
  - ``live-rpc`` (default): Spawns real Antigravity conversations via
    ``ConversationService/CreateConversation`` (reusing ``scripts/org_bus.py``)
    and immediately retires every single conversation via
    ``retire_conversation_tree(cid, archive=True, recursive=False)`` inside a
    strict ``try/finally`` block, followed by a post-run leak sweep.
  - ``fast-spawn``: Benchmarks the local ``BusDaemon`` + warm git worktree pool
    in an isolated temporary git repository with full slot release cleanup.

Zero hardcoded drive-letter paths, zero hardcoded user-home paths, and zero
duplicated model slug literals.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

DEFAULT_COUNT = 50
DEFAULT_CONCURRENCY = 1
DEFAULT_MODE = "live-rpc"
DEFAULT_OUTPUT_REL = Path(".ops") / "benchmarks" / "fast_spawn_live_rpc_50.json"
DEFAULT_P95_GATE_SEC = 3.0
DEFAULT_RETIRE_PREFIX = "[BENCH-LIVE-RPC-RETIRED]"


@dataclass(slots=True)
class SpawnSample:
    """Single benchmark spawn+retire measurement."""

    index: int
    spawn_ms: float
    retire_ms: float
    total_ms: float
    cid: str
    status: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize sample to a JSON-compatible dict."""
        return {
            "index": self.index,
            "spawn_ms": round(self.spawn_ms, 3),
            "retire_ms": round(self.retire_ms, 3),
            "total_ms": round(self.total_ms, 3),
            "cid": self.cid,
            "status": self.status,
            "error": self.error,
        }


def compute_percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile rounded to 4 decimals."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 4)
    clamped = max(0.0, min(100.0, float(pct)))
    rank = (clamped / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    val = ordered[lo] + (ordered[hi] - ordered[lo]) * frac
    return round(float(val), 4)


def compute_stats(values: list[float]) -> dict[str, float]:
    """Return min, mean, p50, p95, p99, max summary statistics."""
    if not values:
        return {
            "min": 0.0,
            "mean": 0.0,
            "p50": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
        }
    return {
        "min": round(float(min(values)), 4),
        "mean": round(float(sum(values) / len(values)), 4),
        "p50": compute_percentile(values, 50.0),
        "p95": compute_percentile(values, 95.0),
        "p99": compute_percentile(values, 99.0),
        "max": round(float(max(values)), 4),
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_git_sha(repo_root: Path | None = None) -> str:
    root = repo_root or _REPO_ROOT
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.stdout.strip()
    except Exception:
        return "unknown"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _probe_tcp_connect_ms(address: str, timeout_s: float = 1.5) -> float | None:
    raw = str(address or "").strip()
    if not raw:
        return None
    if "://" in raw:
        from urllib.parse import urlparse

        parsed = urlparse(raw)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    elif ":" in raw:
        host, port_str = raw.rsplit(":", 1)
        host = host.strip("[]")
        if not port_str.isdigit():
            return None
        port = int(port_str)
    else:
        return None
    if not host or port <= 0:
        return None
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return round((time.perf_counter() - t0) * 1000.0, 3)
    except OSError:
        return None


def _resolve_live_rpc_config(
    *,
    project_id_override: str = "",
    model_override: str = "",
) -> dict[str, str]:
    """Resolve ConversationService credentials, project ID, and configured model."""
    import config_loader
    from fractalpus.bus_cells._cs_endpoint_store import resolve_cs_credentials

    cfg = config_loader.load_config(_REPO_ROOT)
    addr, csrf = resolve_cs_credentials()

    project_id = str(project_id_override or "").strip()
    if not project_id:
        project_id = str(os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    if not project_id:
        project_id = str(cfg.get("antigravity_project_id") or "").strip()

    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    raw_model = str(model_override or "").strip()
    if not raw_model:
        raw_model = str(
            models_cfg.get("worker")
            or models_cfg.get("l3_subagent")
            or models_cfg.get("l2")
            or ""
        ).strip()
    wire_model = config_loader.resolve_model_alias(raw_model, cfg) if raw_model else ""

    return {
        "address": addr,
        "has_csrf": "true" if csrf else "false",
        "project_id": project_id,
        "model": wire_model,
    }


def _build_bottleneck_profile(
    samples: list[SpawnSample],
    *,
    rpc_connect_ms: float | None = None,
    gate_verdict: str = "PASS",
    gate_threshold_s: float = DEFAULT_P95_GATE_SEC,
    p95_s: float = 0.0,
) -> dict[str, Any]:
    spawn_vals = [s.spawn_ms for s in samples if s.spawn_ms >= 0.0]
    retire_vals = [s.retire_ms for s in samples if s.retire_ms >= 0.0]
    total_vals = [s.total_ms for s in samples if s.total_ms >= 0.0]
    spawn_mean_ms = round(sum(spawn_vals) / len(spawn_vals), 3) if spawn_vals else 0.0
    retire_mean_ms = round(sum(retire_vals) / len(retire_vals), 3) if retire_vals else 0.0
    total_mean_ms = round(sum(total_vals) / len(total_vals), 3) if total_vals else 0.0
    denom = spawn_mean_ms + retire_mean_ms
    spawn_share_pct = round((spawn_mean_ms / denom) * 100.0, 2) if denom > 0 else 0.0
    retire_share_pct = round((retire_mean_ms / denom) * 100.0, 2) if denom > 0 else 0.0

    if denom <= 0:
        dominant_phase = "none"
    elif spawn_mean_ms >= retire_mean_ms:
        dominant_phase = "spawn_create_conversation"
    else:
        dominant_phase = "retire_archive"

    errors_sample = [
        {"index": s.index, "cid": s.cid, "error": s.error}
        for s in samples
        if s.error
    ][:10]

    return {
        "gate_verdict": gate_verdict,
        "gate_threshold_s": round(float(gate_threshold_s), 4),
        "p95_s": round(float(p95_s), 4),
        "headroom_s": round(float(gate_threshold_s) - float(p95_s), 4),
        "spawn_mean_ms": spawn_mean_ms,
        "retire_mean_ms": retire_mean_ms,
        "total_mean_ms": total_mean_ms,
        "spawn_share_pct": spawn_share_pct,
        "retire_share_pct": retire_share_pct,
        "dominant_phase": dominant_phase,
        "rpc_connect_ms": rpc_connect_ms,
        "errors_sample": errors_sample,
    }


def _build_receipt(
    *,
    samples: list[SpawnSample],
    count: int,
    concurrency: int,
    mode: str,
    gate_threshold_s: float,
    leak_cids: list[str],
    dry_run: bool = False,
    rpc_connect_ms: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ordered = sorted(samples, key=lambda s: s.index)
    succeeded = sum(1 for s in ordered if s.status in ("ok", "dry_run"))
    failed = sum(1 for s in ordered if s.status == "error")
    error_count = failed
    leak_count = len(leak_cids)

    total_stats_s = compute_stats([s.total_ms / 1000.0 for s in ordered])
    spawn_stats_s = compute_stats([s.spawn_ms / 1000.0 for s in ordered])
    retire_stats_s = compute_stats([s.retire_ms / 1000.0 for s in ordered])

    p95_s = total_stats_s["p95"]
    if dry_run:
        gate_verdict = "PASS" if (error_count == 0 and leak_count == 0) else "FAIL"
    else:
        gate_verdict = (
            "PASS"
            if (p95_s < gate_threshold_s and leak_count == 0 and error_count == 0)
            else "FAIL"
        )

    receipt: dict[str, Any] = {
        "schema_version": "fast_spawn_live_rpc_bench.v1",
        "timestamp_utc": _utc_now_iso(),
        "git_sha": _get_git_sha(_REPO_ROOT),
        "mode": mode,
        "dry_run": dry_run,
        "concurrency": concurrency,
        "count": count,
        "succeeded": succeeded,
        "failed": failed,
        "error_count": error_count,
        "leak_count": leak_count,
        "leak_cids": list(leak_cids),
        "p50_s": total_stats_s["p50"],
        "p95_s": total_stats_s["p95"],
        "p99_s": total_stats_s["p99"],
        "min_s": total_stats_s["min"],
        "max_s": total_stats_s["max"],
        "mean_s": total_stats_s["mean"],
        "spawn_p50_s": spawn_stats_s["p50"],
        "spawn_p95_s": spawn_stats_s["p95"],
        "spawn_p99_s": spawn_stats_s["p99"],
        "spawn_min_s": spawn_stats_s["min"],
        "spawn_max_s": spawn_stats_s["max"],
        "spawn_mean_s": spawn_stats_s["mean"],
        "retire_p50_s": retire_stats_s["p50"],
        "retire_p95_s": retire_stats_s["p95"],
        "retire_p99_s": retire_stats_s["p99"],
        "retire_min_s": retire_stats_s["min"],
        "retire_max_s": retire_stats_s["max"],
        "retire_mean_s": retire_stats_s["mean"],
        "gate_threshold_s": round(float(gate_threshold_s), 4),
        "gate_verdict": gate_verdict,
        "bottleneck_profile": _build_bottleneck_profile(
            ordered,
            rpc_connect_ms=rpc_connect_ms,
            gate_verdict=gate_verdict,
            gate_threshold_s=gate_threshold_s,
            p95_s=p95_s,
        ),
        "samples": [s.to_dict() for s in ordered],
    }
    if extra:
        receipt.update(extra)
    return receipt


def run_benchmark_with_hooks(
    *,
    count: int,
    concurrency: int = DEFAULT_CONCURRENCY,
    mode: str = DEFAULT_MODE,
    p95_gate_sec: float = DEFAULT_P95_GATE_SEC,
    spawn_fn: Callable[[int], str],
    retire_fn: Callable[..., Any],
    dry_run: bool = False,
    rpc_connect_ms: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute ``count`` spawn+retire cycles with strict try/finally and post-run leak sweep."""
    eff_count = max(0, int(count))
    eff_concurrency = max(1, int(concurrency))

    lock = threading.Lock()
    spawned_cids: list[str] = []
    retired_cids: set[str] = set()
    samples: list[SpawnSample] = []

    def _run_one(idx: int) -> SpawnSample:
        cid = ""
        spawn_ms = 0.0
        retire_ms = 0.0
        error_msg: str | None = None
        status = "ok" if not dry_run else "dry_run"
        t_total0 = time.perf_counter()

        try:
            t_spawn0 = time.perf_counter()
            raw_cid = spawn_fn(idx)
            spawn_ms = (time.perf_counter() - t_spawn0) * 1000.0
            cid = str(raw_cid or "").strip()
            if not cid:
                raise RuntimeError("spawn_fn returned an empty conversation_id")
            with lock:
                spawned_cids.append(cid)
        except BaseException as exc:
            if spawn_ms <= 0.0:
                spawn_ms = (time.perf_counter() - t_total0) * 1000.0
            status = "error"
            error_msg = f"spawn_error: {type(exc).__name__}: {exc}"
            maybe_cid = str(getattr(exc, "conversation_id", "") or "").strip()
            if maybe_cid:
                cid = maybe_cid
                with lock:
                    if cid not in spawned_cids:
                        spawned_cids.append(cid)
        finally:
            if cid:
                t_retire0 = time.perf_counter()
                try:
                    retire_fn(cid, archive=True, recursive=False)
                    with lock:
                        retired_cids.add(cid)
                except BaseException as retire_exc:
                    status = "error"
                    retire_err = f"retire_error: {type(retire_exc).__name__}: {retire_exc}"
                    error_msg = f"{error_msg}; {retire_err}" if error_msg else retire_err
                finally:
                    retire_ms = (time.perf_counter() - t_retire0) * 1000.0

        total_ms = (time.perf_counter() - t_total0) * 1000.0
        return SpawnSample(
            index=idx,
            spawn_ms=spawn_ms,
            retire_ms=retire_ms,
            total_ms=total_ms,
            cid=cid,
            status=status,
            error=error_msg,
        )

    if eff_concurrency == 1:
        for i in range(eff_count):
            samples.append(_run_one(i))
    else:
        with ThreadPoolExecutor(max_workers=eff_concurrency) as executor:
            samples = list(executor.map(_run_one, range(eff_count)))

    # Post-run leak sweep: verify every spawned CID was retired; retry stragglers once.
    leak_cids: list[str] = []
    for cid in spawned_cids:
        if cid in retired_cids:
            continue
        try:
            retire_fn(cid, archive=True, recursive=False)
            retired_cids.add(cid)
        except BaseException:
            leak_cids.append(cid)

    return _build_receipt(
        samples=samples,
        count=eff_count,
        concurrency=eff_concurrency,
        mode=mode,
        gate_threshold_s=p95_gate_sec,
        leak_cids=leak_cids,
        dry_run=dry_run,
        rpc_connect_ms=rpc_connect_ms,
        extra=extra,
    )


def _run_live_rpc_benchmark(
    *,
    count: int,
    concurrency: int,
    p95_gate_sec: float,
    project_id_override: str = "",
    model_override: str = "",
) -> dict[str, Any]:
    from fractalpus.bus.retire import (
        fast_retire_conversation,
        get_keepalive_cs_client,
        normalize_loopback_address,
    )
    from fractalpus.bus_cells._cs_endpoint_store import resolve_cs_credentials

    cfg = _resolve_live_rpc_config(
        project_id_override=project_id_override,
        model_override=model_override,
    )
    raw_addr = cfg["address"]
    addr, csrf = resolve_cs_credentials()
    normalized_addr = normalize_loopback_address(addr or raw_addr)
    has_csrf = bool(csrf)
    project_id = cfg["project_id"]
    wire_model = cfg["model"]
    rpc_connect_ms = _probe_tcp_connect_ms(normalized_addr) if normalized_addr else None

    if not normalized_addr or not has_csrf:
        missing = "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN"
        return _build_receipt(
            samples=[],
            count=count,
            concurrency=concurrency,
            mode="live-rpc",
            gate_threshold_s=p95_gate_sec,
            leak_cids=[],
            dry_run=False,
            rpc_connect_ms=rpc_connect_ms,
            extra={
                "error_count": 1,
                "failed": count,
                "gate_verdict": "FAIL",
                "fatal_error": f"Live RPC credentials unavailable: {missing}",
            },
        )
    if not project_id:
        return _build_receipt(
            samples=[],
            count=count,
            concurrency=concurrency,
            mode="live-rpc",
            gate_threshold_s=p95_gate_sec,
            leak_cids=[],
            dry_run=False,
            rpc_connect_ms=rpc_connect_ms,
            extra={
                "error_count": 1,
                "failed": count,
                "gate_verdict": "FAIL",
                "fatal_error": "ANTIGRAVITY_PROJECT_ID missing (and not set in config)",
            },
        )

    spawned_meta: dict[str, tuple[str, list[str]]] = {}
    meta_lock = threading.Lock()

    def _spawn(idx: int) -> str:
        title = f"[BENCH-LIVE-RPC] #{idx:02d}"
        tags = ["bench-live-rpc", "ephemeral-bench"]
        payload = {
            "projectId": project_id,
            "title": title,
            "model": wire_model,
            "tags": tags,
            "prompt": [
                {
                    "text": (
                        "Live RPC latency benchmark probe (#3948). "
                        "This conversation is retired immediately; do not run tools."
                    )
                }
            ],
        }
        client = get_keepalive_cs_client(normalized_addr, csrf, timeout=30.0)
        resp = client.call("CreateConversation", payload)
        conv = (
            resp.get("conversation")
            if isinstance(resp, dict) and isinstance(resp.get("conversation"), dict)
            else resp
        )
        cid = str(conv.get("id") or "").strip() if isinstance(conv, dict) else ""
        if not cid:
            raise RuntimeError(f"CreateConversation returned no id: {resp!r}")
        with meta_lock:
            spawned_meta[cid] = (title, list(tags))
        return cid

    def _retire(cid: str, *, archive: bool = True, recursive: bool = False) -> Any:
        _ = recursive
        with meta_lock:
            meta = spawned_meta.get(cid)
        title_arg = meta[0] if meta is not None else None
        tags_arg = meta[1] if meta is not None else None
        client = get_keepalive_cs_client(normalized_addr, csrf, timeout=30.0)
        return fast_retire_conversation(
            cid,
            archive=archive,
            prefix=DEFAULT_RETIRE_PREFIX,
            title=title_arg,
            tags=tags_arg,
            call_cs_fn=client.call,
        )

    return run_benchmark_with_hooks(
        count=count,
        concurrency=concurrency,
        mode="live-rpc",
        p95_gate_sec=p95_gate_sec,
        spawn_fn=_spawn,
        retire_fn=_retire,
        dry_run=False,
        rpc_connect_ms=rpc_connect_ms,
        extra={
            "project_id": project_id,
            "model": wire_model,
            "ls_address": normalized_addr,
            "fast_retire": True,
            "loopback_normalized": normalized_addr != addr,
        },
    )


def _run_fast_spawn_benchmark(
    *,
    count: int,
    concurrency: int,
    p95_gate_sec: float,
) -> dict[str, Any]:
    from fractalpus.bus import daemon as daemon_mod
    from fractalpus.bus import fast_spawn as fast_spawn_mod
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    def _run_git(cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
            **windows_silent_subprocess_kwargs(),
        )

    with tempfile.TemporaryDirectory(prefix="fp_bench_live_rpc_fast_") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        _run_git(repo, "init")
        _run_git(repo, "config", "user.email", "bench@example.com")
        _run_git(repo, "config", "user.name", "Fractalpus Bench")
        (repo / "README.md").write_text("# fast_spawn bench\n", encoding="utf-8")
        _run_git(repo, "add", "README.md")
        _run_git(repo, "commit", "-m", "initial commit")

        state_path = root / "runtime" / "bus_daemon.json"
        pool_root = root / "runtime" / "warm_pool"
        daemon = daemon_mod.BusDaemon(
            repo_root=repo,
            state_path=state_path,
            port=0,
            pool_root=pool_root,
            target_warm_size=max(1, count),
        )
        cid_to_worktree: dict[str, str] = {}
        wt_lock = threading.Lock()
        warm_pool_target_size = max(1, count)
        try:
            daemon.start()
            t_warm0 = time.perf_counter()
            daemon_mod.send_daemon_request(
                "warm_pool",
                {"count": warm_pool_target_size, "wait": True},
                state_path=state_path,
                timeout_s=120.0,
            )
            warm_pool_prewarm_ms = round((time.perf_counter() - t_warm0) * 1000.0, 3)

            def _spawn(idx: int) -> str:
                r = fast_spawn_mod.fast_spawn(
                    slot=f"bench-{idx:02d}",
                    title=f"Fast Spawn Bench {idx}",
                    prompt="bench_fast_spawn_live_rpc_50",
                    repo_root=repo,
                    use_daemon=True,
                    state_path=state_path,
                    timeout_s=15.0,
                )
                with wt_lock:
                    cid_to_worktree[r.conversation_id] = r.worktree_path
                return r.conversation_id

            def _retire(cid: str, *, archive: bool = True, recursive: bool = False) -> Any:
                _ = archive, recursive
                with wt_lock:
                    wt_path = cid_to_worktree.get(cid, "")
                return daemon_mod.send_daemon_request(
                    "release_slot",
                    {"worktree_path": wt_path, "conversation_id": cid},
                    state_path=state_path,
                    timeout_s=10.0,
                )

            return run_benchmark_with_hooks(
                count=count,
                concurrency=concurrency,
                mode="fast-spawn",
                p95_gate_sec=p95_gate_sec,
                spawn_fn=_spawn,
                retire_fn=_retire,
                dry_run=False,
                extra={
                    "warm_pool_prewarm_ms": warm_pool_prewarm_ms,
                    "warm_pool_target_size": warm_pool_target_size,
                },
            )
        finally:
            daemon.stop()


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Real unmocked 50-spawn live Antigravity RPC benchmark CLI (#3948).",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COUNT,
        help=f"Number of spawn+retire cycles (default: {DEFAULT_COUNT}).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"Concurrent spawn workers (default: {DEFAULT_CONCURRENCY}).",
    )
    parser.add_argument(
        "--mode",
        choices=("live-rpc", "fast-spawn"),
        default=DEFAULT_MODE,
        help=f"Benchmark mode (default: {DEFAULT_MODE}).",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=str(DEFAULT_OUTPUT_REL),
        help=f"JSON receipt output path (default: {DEFAULT_OUTPUT_REL}).",
    )
    parser.add_argument(
        "--p95-gate-sec",
        type=float,
        default=DEFAULT_P95_GATE_SEC,
        help=f"Maximum allowed p95 latency in seconds (default: {DEFAULT_P95_GATE_SEC}).",
    )
    parser.add_argument(
        "--project-id",
        type=str,
        default="",
        help="Optional Antigravity project ID override (live-rpc mode).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="",
        help="Optional model override (live-rpc mode; defaults to configured worker model).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run schema validation without making any live RPC calls (unit tests only).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run:
        receipt = run_benchmark_with_hooks(
            count=args.count,
            concurrency=args.concurrency,
            mode=args.mode,
            p95_gate_sec=args.p95_gate_sec,
            spawn_fn=lambda idx: f"dry-run-cid-{idx:04d}",
            retire_fn=lambda cid, *, archive=True, recursive=False: {
                "conversation_id": cid,
                "archived": archive,
                "recursive": recursive,
            },
            dry_run=True,
        )
    elif args.mode == "live-rpc":
        receipt = _run_live_rpc_benchmark(
            count=args.count,
            concurrency=args.concurrency,
            p95_gate_sec=args.p95_gate_sec,
            project_id_override=args.project_id,
            model_override=args.model,
        )
    else:
        receipt = _run_fast_spawn_benchmark(
            count=args.count,
            concurrency=args.concurrency,
            p95_gate_sec=args.p95_gate_sec,
        )

    out_path = Path(args.output)
    _atomic_write_json(out_path, receipt)

    bp = receipt.get("bottleneck_profile") if isinstance(receipt.get("bottleneck_profile"), dict) else {}
    summary = {
        "output": str(out_path),
        "mode": receipt["mode"],
        "dry_run": receipt["dry_run"],
        "count": receipt["count"],
        "succeeded": receipt["succeeded"],
        "failed": receipt["failed"],
        "error_count": receipt["error_count"],
        "leak_count": receipt["leak_count"],
        "p50_s": receipt["p50_s"],
        "p95_s": receipt["p95_s"],
        "p99_s": receipt["p99_s"],
        "mean_s": receipt["mean_s"],
        "max_s": receipt["max_s"],
        "spawn_p50_s": receipt["spawn_p50_s"],
        "spawn_p95_s": receipt["spawn_p95_s"],
        "retire_p50_s": receipt["retire_p50_s"],
        "retire_p95_s": receipt["retire_p95_s"],
        "dominant_phase": bp.get("dominant_phase", "none"),
        "gate_threshold_s": receipt["gate_threshold_s"],
        "gate_verdict": receipt["gate_verdict"],
    }
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if receipt["gate_verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
