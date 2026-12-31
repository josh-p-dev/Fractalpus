"""Multi-Project Hub 20-Repo Scale Stress Crucible (Issue #4981).

Provisions N sterile temporary git repositories (default 20, parameterizable
with zero hardcoded upper cap), enrolls them concurrently into ONE
single-process ``MultiRepoAutopilotHub``, and executes multi-tick stress
verification measuring:
- Live process RSS delta (default budget ``<100MB``),
- Per-tick p50 / p95 / max latency (default p95 target ``<500ms``),
- Zero timeouts (enforced via ``TickLatencyGuard``),
- Cryptographic sentinel cross-repo isolation proving zero cross-repo file
  leakage across all enrolled repositories,
- Deterministic temporary directory cleanup in ``try/finally``.
"""

from __future__ import annotations

import gc
import hashlib
import json
import math
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_flywheel_crucible import measure_current_rss_mb
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    list_enrolled_repos,
)
from fractalpus.autopilot.tick_latency_guard import (
    CLASS_TIMEOUT,
    TickLatencyGuard,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_GIT_TIMEOUT_SECONDS",
    "DEFAULT_MAX_P95_MS",
    "DEFAULT_MAX_RSS_DELTA_MB",
    "DEFAULT_REPO_COUNT",
    "DEFAULT_TICKS",
    "HUB_SCALE_SCHEMA_VERSION",
    "HubScaleCrucibleReport",
    "RepoScaleReceipt",
    "run_hub_scale_crucible",
]

HUB_SCALE_SCHEMA_VERSION: str = "fractalpus.hub_scale_crucible.v1"
DEFAULT_REPO_COUNT: int = 20
DEFAULT_TICKS: int = 3
DEFAULT_MAX_RSS_DELTA_MB: float = 100.0
DEFAULT_MAX_P95_MS: float = 500.0
DEFAULT_GIT_TIMEOUT_SECONDS: float = 30.0


@dataclass(frozen=True)
class RepoScaleReceipt:
    """Structured per-repository scale and isolation receipt."""

    repo_id: str
    repo_dir: str
    sentinel_sha256: str
    git_ok: bool
    enrolled: bool
    ticks_completed: int
    tick_latencies_ms: list[float] = field(default_factory=list)
    isolation_ok: bool = True
    leaked_sentinels: list[str] = field(default_factory=list)
    unexpected_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HubScaleCrucibleReport:
    """Aggregate JSON-serializable scale stress crucible report."""

    schema_version: str
    ok: bool
    repo_count: int
    enrolled_count: int
    ticks_requested: int
    ticks_executed: int
    hub_pid: int
    rss_before_mb: float
    rss_after_mb: float
    rss_delta_mb: float
    max_rss_delta_mb: float
    rss_within_budget: bool
    p50_tick_ms: float
    p95_tick_ms: float
    max_tick_ms: float
    max_p95_ms: float
    latency_within_budget: bool
    timeouts: int
    zero_timeouts: bool
    isolation_verified: bool
    cross_repo_leaks: list[dict[str, Any]]
    temp_root: str
    temp_cleaned: bool
    total_elapsed_ms: float
    per_repo: list[dict[str, Any]]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _compute_sentinel_digest(repo_id: str, token: str) -> str:
    payload = f"{repo_id}:{token}".encode()
    return hashlib.sha256(payload).hexdigest()


def _rmtree_safe(path: Path) -> None:
    """Deterministically remove a directory tree, clearing Windows read-only git bits."""

    def _handle_remove_readonly(func: Any, target: str, _exc: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            pass

    if not path.exists():
        return
    try:
        shutil.rmtree(path, onexc=_handle_remove_readonly)
    except TypeError:
        shutil.rmtree(path, onerror=_handle_remove_readonly)
    except OSError:
        shutil.rmtree(path, ignore_errors=True)


def _require_positive_finite(name: str, value: float) -> float:
    """Validate that a numeric threshold/timeout is a finite float > 0."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a positive finite number, got bool")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return parsed


def _percentile(samples: list[float], pct: float) -> float:
    if not math.isfinite(pct) or pct < 0.0 or pct > 100.0:
        raise ValueError(f"pct must be a finite number in [0, 100], got {pct!r}")
    if not samples:
        return 0.0
    for sample in samples:
        if not math.isfinite(sample):
            raise ValueError(f"non-finite sample in latency percentiles: {sample!r}")
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 3)


def _run_git(cwd: Path, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    kwargs = windows_silent_subprocess_kwargs()
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **kwargs,
    )


def _provision_sterile_repo(
    base_dir: Path,
    index: int,
    *,
    git_timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Create one sterile temporary git repository with a unique cryptographic sentinel."""
    repo_id = f"repo_{index:03d}"
    repo_dir = (base_dir / repo_id).resolve()
    repo_dir.mkdir(parents=True, exist_ok=True)

    token = f"SENTINEL-{repo_id}-{secrets.token_hex(16)}"
    digest = _compute_sentinel_digest(repo_id, token)

    sentinel_payload = {
        "repo_id": repo_id,
        "token": token,
        "sha256": digest,
    }
    (repo_dir / "README.md").write_text(
        f"# Sterile Crucible Repo {repo_id}\n",
        encoding="utf-8",
    )
    (repo_dir / "SENTINEL.json").write_text(
        json.dumps(sentinel_payload, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )

    git_ok = True
    errors: list[str] = []
    for args in (
        ["init"],
        ["config", "user.name", "Hub Scale Crucible"],
        ["config", "user.email", "hub-scale@fractalpus.local"],
        ["add", "README.md", "SENTINEL.json"],
        ["commit", "-m", f"init {repo_id}"],
    ):
        try:
            proc = _run_git(repo_dir, args, timeout=git_timeout)
            if proc.returncode != 0:
                git_ok = False
                errors.append(f"git {' '.join(args)} failed (rc={proc.returncode})")
                break
        except (OSError, subprocess.TimeoutExpired) as exc:
            git_ok = False
            errors.append(f"git {' '.join(args)} error: {exc}")
            break

    return {
        "repo_id": repo_id,
        "repo_dir": repo_dir,
        "token": token,
        "sha256": digest,
        "git_ok": git_ok,
        "errors": errors,
    }


def _verify_cross_repo_isolation(
    repo_specs: list[dict[str, Any]],
    *,
    expected_ticks: int,
) -> tuple[bool, list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Verify zero cross-repo file or sentinel leakage across all repositories."""
    if not repo_specs or int(expected_ticks) < 1:
        return False, [], {}
    all_tokens = {spec["repo_id"]: spec["token"] for spec in repo_specs}
    leaks: list[dict[str, Any]] = []
    per_repo_isolation: dict[str, dict[str, Any]] = {}

    allowed_files = {
        "README.md",
        "SENTINEL.json",
        ".ops/autopilot_daemon.json",
        *(f".ops/tick_{i}.json" for i in range(1, expected_ticks + 1)),
    }

    for spec in repo_specs:
        repo_id = str(spec["repo_id"])
        repo_dir = Path(spec["repo_dir"])
        own_token = str(spec["token"])
        own_sha = str(spec["sha256"])
        repo_leaks: list[str] = []
        unexpected: list[str] = []
        repo_errors: list[str] = []

        # 1. Verify own sentinel integrity
        sentinel_path = repo_dir / "SENTINEL.json"
        if not sentinel_path.is_file():
            repo_errors.append("missing_sentinel_file")
        else:
            try:
                data = json.loads(sentinel_path.read_text(encoding="utf-8"))
                if data.get("token") != own_token or data.get("sha256") != own_sha:
                    repo_errors.append("sentinel_digest_mismatch")
            except (OSError, ValueError, TypeError) as exc:
                repo_errors.append(f"sentinel_read_error:{exc}")

        # 2. Verify expected tick receipts and hub heartbeat exist
        for tick_idx in range(1, expected_ticks + 1):
            tick_file = repo_dir / ".ops" / f"tick_{tick_idx}.json"
            if not tick_file.is_file():
                repo_errors.append(f"missing_tick_receipt:{tick_idx}")
            else:
                try:
                    tick_data = json.loads(tick_file.read_text(encoding="utf-8"))
                    if tick_data.get("token") != own_token or tick_data.get("repo_id") != repo_id:
                        repo_errors.append(f"tick_receipt_mismatch:{tick_idx}")
                except (OSError, ValueError, TypeError) as exc:
                    repo_errors.append(f"tick_receipt_read_error:{tick_idx}:{exc}")

        # 3. Walk all non-.git files to verify zero foreign sentinels and zero unexpected files
        for path in repo_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_dir).as_posix()
            if rel == ".git" or rel.startswith(".git/"):
                continue
            if rel not in allowed_files:
                unexpected.append(rel)
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError as exc:
                repo_errors.append(f"file_read_error:{rel}:{exc}")
                continue
            for other_id, other_token in all_tokens.items():
                if other_id != repo_id and other_token in content:
                    repo_leaks.append(f"{other_id}@{rel}")
                    leaks.append(
                        {
                            "target_repo": repo_id,
                            "source_repo": other_id,
                            "file": rel,
                        }
                    )

        iso_ok = not repo_leaks and not unexpected and not repo_errors
        per_repo_isolation[repo_id] = {
            "isolation_ok": iso_ok,
            "leaked_sentinels": repo_leaks,
            "unexpected_files": unexpected,
            "errors": repo_errors,
        }

    overall_ok = (
        not leaks
        and all(info["isolation_ok"] for info in per_repo_isolation.values())
    )
    return overall_ok, leaks, per_repo_isolation


def run_hub_scale_crucible(
    *,
    repo_count: int = DEFAULT_REPO_COUNT,
    ticks: int = DEFAULT_TICKS,
    max_rss_delta_mb: float = DEFAULT_MAX_RSS_DELTA_MB,
    max_p95_ms: float = DEFAULT_MAX_P95_MS,
    keep_temp: bool = False,
    git_timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run the Multi-Project Hub N-repo scale stress crucible in-process."""
    if isinstance(repo_count, bool) or int(repo_count) < 1:
        raise ValueError("repo_count must be >= 1")
    if isinstance(ticks, bool) or int(ticks) < 1:
        raise ValueError("ticks must be >= 1")

    n_repos = int(repo_count)
    n_ticks = int(ticks)
    rss_budget = _require_positive_finite("max_rss_delta_mb", max_rss_delta_mb)
    p95_budget = _require_positive_finite("max_p95_ms", max_p95_ms)
    git_timeout = _require_positive_finite("git_timeout", git_timeout)

    started_wall = time.perf_counter()
    temp_root = Path(tempfile.mkdtemp(prefix="fractalpus_hub_scale_")).resolve()
    repos_root = temp_root / "repos"
    hub_dir = temp_root / "hub"
    repos_root.mkdir(parents=True, exist_ok=True)
    hub_dir.mkdir(parents=True, exist_ok=True)

    gc.collect()
    rss_before_mb = measure_current_rss_mb()

    repo_specs: list[dict[str, Any]] = []
    enrolled_map: dict[str, bool] = {}
    latencies_by_repo: dict[str, list[float]] = {}
    all_latencies_ms: list[float] = []
    timeouts = 0
    ticks_executed = 0
    top_error: str | None = None
    isolation_verified = False
    cross_repo_leaks: list[dict[str, Any]] = []
    per_repo_isolation: dict[str, dict[str, Any]] = {}

    try:
        # 1. Provision N sterile temporary git repos concurrently (zero invented caps)
        with ThreadPoolExecutor() as pool:
            futures = [
                pool.submit(
                    _provision_sterile_repo,
                    repos_root,
                    idx,
                    git_timeout=git_timeout,
                )
                for idx in range(1, n_repos + 1)
            ]
            repo_specs = [fut.result() for fut in futures]

        spec_by_dir: dict[str, dict[str, Any]] = {}
        for spec in repo_specs:
            norm = os.path.normcase(str(Path(spec["repo_dir"]).resolve())) if os.name == "nt" else str(Path(spec["repo_dir"]).resolve())
            spec_by_dir[norm] = spec
            latencies_by_repo[str(spec["repo_id"])] = []

        # 2. Enroll all N repos concurrently into ONE single-process hub registry
        def _enroll_one(spec: dict[str, Any]) -> tuple[str, bool]:
            entry = enroll_repo(
                spec["repo_dir"],
                interval=0.05,
                dry_run=True,
                hub_dir=hub_dir,
            )
            return str(spec["repo_id"]), bool(entry.get("repo_dir"))

        with ThreadPoolExecutor() as pool:
            enroll_futures = [pool.submit(_enroll_one, spec) for spec in repo_specs]
            for fut in enroll_futures:
                rid, ok_flag = fut.result()
                enrolled_map[rid] = ok_flag

        enrolled_list = list_enrolled_repos(hub_dir=hub_dir)
        enrolled_count = len(enrolled_list)

        # 3. Single-process MultiRepoAutopilotHub with TickLatencyGuard + sentinel tick worker
        latency_guard = TickLatencyGuard(default_budget_ms=p95_budget)
        tick_counters: dict[str, int] = {str(spec["repo_id"]): 0 for spec in repo_specs}

        def _isolated_tick(repo_dir: Path, _entry: Mapping[str, Any]) -> dict[str, Any]:
            norm = os.path.normcase(str(repo_dir.resolve())) if os.name == "nt" else str(repo_dir.resolve())
            spec = spec_by_dir[norm]
            repo_id = str(spec["repo_id"])

            def _do_repo_work() -> dict[str, Any]:
                sentinel_data = json.loads(
                    (repo_dir / "SENTINEL.json").read_text(encoding="utf-8")
                )
                if sentinel_data.get("token") != spec["token"]:
                    return {"status": "error", "last_errors": ["sentinel_token_mismatch"]}
                tick_counters[repo_id] += 1
                tick_num = tick_counters[repo_id]
                ops_dir = repo_dir / ".ops"
                ops_dir.mkdir(parents=True, exist_ok=True)
                receipt_path = ops_dir / f"tick_{tick_num}.json"
                receipt_path.write_text(
                    json.dumps(
                        {
                            "repo_id": repo_id,
                            "tick": tick_num,
                            "token": spec["token"],
                            "sha256": spec["sha256"],
                        },
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                return {"status": "running", "repo_id": repo_id, "tick": tick_num}

            guarded = latency_guard.run_tick(repo_id, _do_repo_work, budget_ms=p95_budget)
            if guarded.timed_out or guarded.classification == CLASS_TIMEOUT:
                nonlocal timeouts
                timeouts += 1
                return {"status": "error", "last_errors": [f"timeout:{repo_id}"]}
            if not guarded.ok:
                return {"status": "error", "last_errors": [str(guarded.error or "tick_failed")]}
            return dict(guarded.value) if isinstance(guarded.value, dict) else {"status": "running"}

        hub = MultiRepoAutopilotHub(
            hub_dir=hub_dir,
            poll_interval=0.05,
            tick_fn=_isolated_tick,
            use_adaptive_scheduler=False,
        )

        # 4. Execute multi-tick stress verification across all N repos
        for _tick_pass in range(n_ticks):
            hub._next_due.clear()
            pass_receipts = hub.run_once()
            for rec in pass_receipts:
                ticks_executed += 1
                dur = float(rec.get("duration_ms", 0.0))
                if not math.isfinite(dur) or dur < 0.0:
                    raise ValueError(f"non-finite or negative tick duration_ms: {dur!r}")
                all_latencies_ms.append(dur)
                rec_dir = Path(str(rec.get("repo_dir", ""))).resolve()
                norm = os.path.normcase(str(rec_dir)) if os.name == "nt" else str(rec_dir)
                spec = spec_by_dir.get(norm)
                if spec is not None:
                    latencies_by_repo[str(spec["repo_id"])].append(dur)

        # 5. Verify cryptographic cross-repo isolation
        isolation_verified, cross_repo_leaks, per_repo_isolation = _verify_cross_repo_isolation(
            repo_specs,
            expected_ticks=n_ticks,
        )

    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        top_error = f"{type(exc).__name__}: {exc}"
        enrolled_count = len(enrolled_map)
    finally:
        gc.collect()
        rss_after_mb = measure_current_rss_mb()
        if not keep_temp:
            _rmtree_safe(temp_root)
        temp_cleaned = not temp_root.exists()

    rss_finite = (
        math.isfinite(rss_before_mb)
        and math.isfinite(rss_after_mb)
        and rss_before_mb >= 0.0
        and rss_after_mb >= 0.0
    )
    rss_delta_mb = round(max(0.0, rss_after_mb - rss_before_mb), 3) if rss_finite else float("nan")
    rss_within_budget = rss_finite and math.isfinite(rss_delta_mb) and rss_delta_mb <= rss_budget

    p50_tick_ms = _percentile(all_latencies_ms, 50.0)
    p95_tick_ms = _percentile(all_latencies_ms, 95.0)
    max_tick_ms = round(max(all_latencies_ms), 3) if all_latencies_ms else 0.0
    latency_within_budget = (
        bool(all_latencies_ms)
        and math.isfinite(p95_tick_ms)
        and p95_tick_ms <= p95_budget
    )
    zero_timeouts = timeouts == 0

    per_repo_receipts: list[dict[str, Any]] = []
    all_git_ok = True
    for spec in repo_specs:
        rid = str(spec["repo_id"])
        iso = per_repo_isolation.get(rid, {})
        git_ok = bool(spec.get("git_ok", False))
        if not git_ok:
            all_git_ok = False
        receipt = RepoScaleReceipt(
            repo_id=rid,
            repo_dir=str(spec["repo_dir"]),
            sentinel_sha256=str(spec["sha256"]),
            git_ok=git_ok,
            enrolled=bool(enrolled_map.get(rid, False)),
            ticks_completed=len(latencies_by_repo.get(rid, [])),
            tick_latencies_ms=latencies_by_repo.get(rid, []),
            isolation_ok=bool(iso.get("isolation_ok", False)),
            leaked_sentinels=list(iso.get("leaked_sentinels", [])),
            unexpected_files=list(iso.get("unexpected_files", [])),
            errors=[*list(spec.get("errors", [])), *list(iso.get("errors", []))],
        )
        per_repo_receipts.append(receipt.to_dict())

    overall_ok = (
        top_error is None
        and all_git_ok
        and enrolled_count == n_repos
        and ticks_executed == n_repos * n_ticks
        and rss_within_budget
        and latency_within_budget
        and zero_timeouts
        and isolation_verified
    )

    total_elapsed_ms = round((time.perf_counter() - started_wall) * 1000.0, 3)

    report = HubScaleCrucibleReport(
        schema_version=HUB_SCALE_SCHEMA_VERSION,
        ok=overall_ok,
        repo_count=n_repos,
        enrolled_count=enrolled_count,
        ticks_requested=n_ticks,
        ticks_executed=ticks_executed,
        hub_pid=os.getpid(),
        rss_before_mb=rss_before_mb,
        rss_after_mb=rss_after_mb,
        rss_delta_mb=rss_delta_mb,
        max_rss_delta_mb=rss_budget,
        rss_within_budget=rss_within_budget,
        p50_tick_ms=p50_tick_ms,
        p95_tick_ms=p95_tick_ms,
        max_tick_ms=max_tick_ms,
        max_p95_ms=p95_budget,
        latency_within_budget=latency_within_budget,
        timeouts=timeouts,
        zero_timeouts=zero_timeouts,
        isolation_verified=isolation_verified,
        cross_repo_leaks=cross_repo_leaks,
        temp_root=str(temp_root),
        temp_cleaned=temp_cleaned,
        total_elapsed_ms=total_elapsed_ms,
        per_repo=per_repo_receipts,
        error=top_error,
    )
    return report.to_dict()
