"""Zero-token PR autopilot, CI failure diagnosis, speculative stacking, drain, and stall monitor."""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.os_backpressure_wave_governor import (
    _utc_now_iso,
)
from fractalpus.autopilot.phase4_semantic_gate import (
    AST_MERGE_DRIVERS,
    normalize_ast_merge_driver,
    run_phase4_semantic_gate,
    run_semistructured_ast_merge,
)

SUCCESS_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
FAILURE_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED"})
DONE_STATES = frozenset({"DONE", "COMPLETED", "KILLED", "CLOSED", "MERGED"})

_FAILING_STATES: frozenset[str] = frozenset({
    "FAILURE",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
})
_PENDING_STATES: frozenset[str] = frozenset({
    "PENDING",
    "IN_PROGRESS",
    "QUEUED",
    "WAITING",
    "REQUESTED",
})
_PASSING_STATES: frozenset[str] = frozenset({
    "SUCCESS",
    "NEUTRAL",
    "SKIPPED",
})

SHARED_CONFIG_BARRIERS: frozenset[str] = frozenset({
    "pyproject.toml",
    "contract.sha256",
    "plugin.json",
    "fractalpus.config.json",
    "hooks/hooks.json",
    "hooks.json",
})

DEFAULT_SUBPROCESS_TIMEOUT = 60.0
DEFAULT_GH_TIMEOUT = 30.0
DEFAULT_MAX_BATCH_SIZE = 64
DEFAULT_MAX_BISECT_DEPTH = 8
DEFAULT_MAX_REBASE_ATTEMPTS = 6

GH_RATE_LIMIT_EXIT_CODE = 75
RATE_LIMIT_BACKOFF_SCHEDULE: tuple[float, ...] = (2.0, 4.0, 8.0)
RATE_LIMIT_MAX_RETRIES = 3
RATE_LIMIT_MAX_BACKOFF_SECONDS = 60.0

ZERO_SHA = "0000000000000000000000000000000000000000"

_RATE_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bHTTP\s+403\b", re.IGNORECASE),
    re.compile(r"\bHTTP\s+429\b", re.IGNORECASE),
    re.compile(r"\b403\s+Forbidden\b", re.IGNORECASE),
    re.compile(r"\b429\s+Too\s+Many\s+Requests\b", re.IGNORECASE),
    re.compile(r"API\s+rate\s+limit\s+exceeded", re.IGNORECASE),
    re.compile(r"secondary\s+rate\s+limit", re.IGNORECASE),
    re.compile(r"abuse\s+detection", re.IGNORECASE),
    re.compile(r"rate\s+limit\s+exceeded", re.IGNORECASE),
)

_DEPENDS_ON_LINE_RE = re.compile(r"(?im)\bDepends-on\s*:\s*([^\n]+)")
_PR_REF_RE = re.compile(r"#(\d+)\b")


class RateLimitExceededError(RuntimeError):
    """Raised when GitHub API HTTP 403/429 backoff retries are exhausted."""

    exit_code: int = GH_RATE_LIMIT_EXIT_CODE

    def __init__(self, message: str, *, attempts: int = 0) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass(frozen=True)
class CommandResult:
    """Result of running an external command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[[list[str], str | None], CommandResult]


def _default_runner(
    cmd: list[str],
    cwd: str | None = None,
    timeout: float | None = None,
) -> CommandResult:
    if timeout is None:
        timeout = DEFAULT_GH_TIMEOUT if (cmd and cmd[0] == "gh") else DEFAULT_SUBPROCESS_TIMEOUT
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(
            returncode=124,
            stdout="",
            stderr=f"Command timed out after {timeout}s: {cmd[0] if cmd else ''}",
        )
    return CommandResult(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def _default_drain_runner(
    cmd: list[str],
    *,
    capture_output: bool = True,
    text: bool = True,
    check: bool = False,
    timeout: float = DEFAULT_GH_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            capture_output=capture_output,
            text=text,
            encoding="utf-8",
            errors="replace",
            check=check,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"Command timed out after {timeout}s: {cmd[0] if cmd else ''}",
        )


def _is_rate_limit_response(returncode: int, stdout: str, stderr: str) -> bool:
    if returncode == 0:
        return False
    combined = f"{stderr or ''}\n{stdout or ''}"
    return any(pat.search(combined) for pat in _RATE_LIMIT_PATTERNS)


def _compute_backoff_delay(
    retry_index: int,
    *,
    schedule: tuple[float, ...] = RATE_LIMIT_BACKOFF_SCHEDULE,
    max_backoff: float = RATE_LIMIT_MAX_BACKOFF_SECONDS,
    jitter_fn: Callable[[float], float] | None = None,
) -> float:
    if retry_index < len(schedule):
        base = float(schedule[retry_index])
    else:
        base = float(schedule[-1]) * (2.0 ** (retry_index - len(schedule) + 1))
    jitter = (
        float(jitter_fn(base))
        if jitter_fn is not None
        else random.uniform(0.0, base * 0.25)
    )
    return min(max(0.0, base + jitter), float(max_backoff))


def _invoke_gh_cmd_with_backoff(
    cmd: list[str],
    runner: CommandRunner,
    *,
    timeout: float = DEFAULT_GH_TIMEOUT,
    max_retries: int = RATE_LIMIT_MAX_RETRIES,
    schedule: tuple[float, ...] = RATE_LIMIT_BACKOFF_SCHEDULE,
    max_backoff: float = RATE_LIMIT_MAX_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] | None = None,
    jitter_fn: Callable[[float], float] | None = None,
    on_rate_limit: Callable[[], None] | None = None,
) -> CommandResult:
    """Execute a gh command with unified timeout and HTTP 403/429 jittered backoff."""
    sleeper = sleep_fn or time.sleep
    attempts = 0
    while True:
        attempts += 1
        if runner is _default_runner:
            res = _default_runner(cmd, None, timeout=timeout)
        else:
            res = runner(cmd, None)
        if not _is_rate_limit_response(res.returncode, res.stdout, res.stderr):
            return res
        if on_rate_limit is not None:
            on_rate_limit()
        if attempts > max_retries:
            detail = (res.stderr or res.stdout or f"gh exited {res.returncode}").strip()
            raise RateLimitExceededError(
                f"GitHub rate limit persisted after {max_retries} retries: {detail}",
                attempts=attempts,
            )
        delay = _compute_backoff_delay(
            attempts - 1,
            schedule=schedule,
            max_backoff=max_backoff,
            jitter_fn=jitter_fn,
        )
        sleeper(delay)


def _invoke_drain_runner_with_backoff(
    cmd: list[str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    *,
    timeout: float = DEFAULT_GH_TIMEOUT,
    max_retries: int = RATE_LIMIT_MAX_RETRIES,
    schedule: tuple[float, ...] = RATE_LIMIT_BACKOFF_SCHEDULE,
    max_backoff: float = RATE_LIMIT_MAX_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] | None = None,
    jitter_fn: Callable[[float], float] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a drain subprocess command with 30s timeout and HTTP 403/429 backoff."""
    sleeper = sleep_fn or time.sleep
    attempts = 0
    while True:
        attempts += 1
        if runner is _default_drain_runner:
            proc = _default_drain_runner(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        else:
            proc = runner(cmd, capture_output=True, text=True, check=False)
        if not _is_rate_limit_response(proc.returncode, proc.stdout or "", proc.stderr or ""):
            return proc
        if attempts > max_retries:
            detail = (proc.stderr or proc.stdout or f"gh exited {proc.returncode}").strip()
            raise RateLimitExceededError(
                f"GitHub rate limit persisted after {max_retries} retries: {detail}",
                attempts=attempts,
            )
        delay = _compute_backoff_delay(
            attempts - 1,
            schedule=schedule,
            max_backoff=max_backoff,
            jitter_fn=jitter_fn,
        )
        sleeper(delay)


def _atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Atomically write text using mkstemp in the target directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _is_valid_head_sha(sha: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", sha or ""))


def _normalize_path_ntfs(raw_path: str) -> str:
    """Normalize a file path for case-insensitive NTFS overlap comparison."""
    norm = raw_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    norm = re.sub(r"/{2,}", "/", norm)
    return norm.lower()


def _is_config_barrier(norm_path: str) -> bool:
    """Return True if a normalized path matches a shared config/schema barrier."""
    if norm_path in SHARED_CONFIG_BARRIERS:
        return True
    basename = norm_path.rsplit("/", 1)[-1]
    return basename in SHARED_CONFIG_BARRIERS


def _extract_depends_on_edges(body: str) -> set[int]:
    """Extract PR numbers referenced by `Depends-on: #N` lines in a PR body."""
    deps: set[int] = set()
    for match in _DEPENDS_ON_LINE_RE.finditer(body or ""):
        for pr_match in _PR_REF_RE.finditer(match.group(1)):
            deps.add(int(pr_match.group(1)))
    return deps


def _has_complete_file_evidence(pr_data: dict[str, Any]) -> tuple[bool, str | None]:
    if "files" not in pr_data or pr_data.get("files") is None:
        return False, "MISSING_FILE_EVIDENCE"
    files = pr_data.get("files")
    if not isinstance(files, list) or len(files) == 0:
        return False, "INCOMPLETE_FILE_EVIDENCE"
    for item in files:
        if isinstance(item, str):
            if not item.strip():
                return False, "INCOMPLETE_FILE_EVIDENCE"
        elif isinstance(item, dict):
            if not str(item.get("path") or "").strip():
                return False, "INCOMPLETE_FILE_EVIDENCE"
        else:
            return False, "INCOMPLETE_FILE_EVIDENCE"
    return True, None


def _parse_pr_files(pr_data: dict[str, Any]) -> set[str]:
    files = pr_data.get("files")
    if not isinstance(files, list):
        return set()
    result: set[str] = set()
    for item in files:
        if isinstance(item, str) and item.strip():
            result.add(item)
        elif isinstance(item, dict) and str(item.get("path") or "").strip():
            result.add(str(item["path"]))
    return result


class TrainGraph:
    """Union-Find dependency graph over PRs for streaming merge trains.

    Unions PRs when they share:
    1. Normalized case-insensitive NTFS file paths.
    2. Shared config/schema barriers (`SHARED_CONFIG_BARRIERS`).
    3. `Depends-on: #<N>` PR body edges (when both PRs are in the graph).
    """

    def __init__(self, prs: Sequence[dict[str, Any]]) -> None:
        self._prs: dict[int, dict[str, Any]] = {}
        self._parent: dict[int, int] = {}
        self._rank: dict[int, int] = {}
        self._norm_files: dict[int, set[str]] = {}
        self._barriers: dict[int, list[str]] = {}
        self._deps: dict[int, list[int]] = {}
        self._neighbors: dict[int, set[int]] = {}

        for pr in prs:
            num = int(pr["number"])
            self._prs[num] = pr
            self._parent[num] = num
            self._rank[num] = 0
            normed = {_normalize_path_ntfs(p) for p in _parse_pr_files(pr) if p.strip()}
            self._norm_files[num] = normed
            self._barriers[num] = sorted(p for p in normed if _is_config_barrier(p))
            self._deps[num] = sorted(_extract_depends_on_edges(str(pr.get("body") or "")))
            self._neighbors[num] = set()

        self._build_edges()

    @classmethod
    def from_prs(cls, prs: Sequence[dict[str, Any]]) -> TrainGraph:
        return cls(prs)

    def find(self, x: int) -> int:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:
            nxt = self._parent[x]
            self._parent[x] = root
            x = nxt
        return root

    def union(self, a: int, b: int) -> None:
        if a == b or a not in self._parent or b not in self._parent:
            return
        self._neighbors[a].add(b)
        self._neighbors[b].add(a)
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self._rank[ra] < self._rank[rb]:
            ra, rb = rb, ra
        self._parent[rb] = ra
        if self._rank[ra] == self._rank[rb]:
            self._rank[ra] += 1

    def _build_edges(self) -> None:
        nums = sorted(self._prs)

        # 1. Normalized case-insensitive NTFS file overlaps.
        file_owners: dict[str, list[int]] = {}
        for num in nums:
            for norm_path in self._norm_files[num]:
                file_owners.setdefault(norm_path, []).append(num)
        for owners in file_owners.values():
            if len(owners) >= 2:
                head = owners[0]
                for other in owners[1:]:
                    self.union(head, other)

        # 2. Shared config/schema barriers.
        barrier_prs = [num for num in nums if self._barriers[num]]
        if len(barrier_prs) >= 2:
            head = barrier_prs[0]
            for other in barrier_prs[1:]:
                self.union(head, other)

        # 3. Depends-on: #<N> edges.
        for num in nums:
            for dep in self._deps[num]:
                if dep in self._prs and dep != num:
                    self.union(num, dep)

    def components(self) -> list[list[int]]:
        """Return sorted connected components of PR numbers."""
        groups: dict[int, list[int]] = {}
        for num in sorted(self._prs):
            groups.setdefault(self.find(num), []).append(num)
        return sorted(groups.values(), key=lambda c: c[0])

    def singletons(self) -> list[list[int]]:
        """Return connected components with |C| == 1."""
        return [comp for comp in self.components() if len(comp) == 1]

    def coupled_batches(
        self,
        *,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    ) -> list[list[int]]:
        """Return connected components with |C| >= 2, chunked to max_batch_size."""
        limit = max(1, int(max_batch_size))
        batches: list[list[int]] = []
        for comp in self.components():
            if len(comp) < 2:
                continue
            for idx in range(0, len(comp), limit):
                batches.append(comp[idx : idx + limit])
        return batches

    def overlap_matrix(self) -> dict[int, list[int]]:
        """Return sorted neighbor list for each PR."""
        return {num: sorted(self._neighbors[num]) for num in sorted(self._prs)}

    def barriers_by_pr(self) -> dict[int, list[str]]:
        return {num: list(self._barriers[num]) for num in sorted(self._prs)}

    def dependencies(self) -> dict[int, list[int]]:
        return {num: list(self._deps[num]) for num in sorted(self._prs)}


def bisect_coupled_batch(
    batch: Sequence[int],
    evaluator: Callable[[list[int]], bool],
    *,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    max_bisect_depth: int = DEFAULT_MAX_BISECT_DEPTH,
) -> dict[str, Any]:
    """Gate and bisect a coupled batch with bounded size and recursion depth."""
    limit = max(1, int(max_batch_size))
    depth_cap = max(0, int(max_bisect_depth))
    items = list(batch)[:limit]
    overflow = list(batch)[limit:]
    passing: list[int] = []
    failing: list[int] = []
    max_depth_seen = 0
    depth_limited = False

    def _recurse(chunk: list[int], depth: int) -> None:
        nonlocal max_depth_seen, depth_limited
        if not chunk:
            return
        max_depth_seen = max(max_depth_seen, depth)
        if evaluator(chunk):
            passing.extend(chunk)
            return
        if len(chunk) == 1 or depth >= depth_cap:
            if len(chunk) > 1 and depth >= depth_cap:
                depth_limited = True
            failing.extend(chunk)
            return
        mid = len(chunk) // 2
        _recurse(chunk[:mid], depth + 1)
        _recurse(chunk[mid:], depth + 1)

    _recurse(items, 0)
    return {
        "passing": passing,
        "failing": failing,
        "overflow": overflow,
        "max_batch_size": limit,
        "max_bisect_depth": depth_cap,
        "depth_reached": max_depth_seen,
        "depth_limited": depth_limited,
    }


def _split_repo_owner_name(repo: str) -> tuple[str, str]:
    parts = [p.strip() for p in repo.split("/", 1)]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Expected repo in 'owner/name' format, got: {repo!r}")
    return parts[0], parts[1]


def update_branch_cas(
    pr_number: int,
    expected_head_sha: str,
    *,
    repo: str | None = None,
    runner: CommandRunner | None = None,
    max_attempts: int = DEFAULT_MAX_REBASE_ATTEMPTS,
    sleep_fn: Callable[[float], None] | None = None,
    jitter_fn: Callable[[float], float] | None = None,
) -> dict[str, Any]:
    """Zero-force-push CAS branch update via GitHub REST API `update-branch`.

    Calls `PUT /repos/{owner}/{repo}/pulls/{number}/update-branch` with
    `expected_head_sha` as a compare-and-swap guard. Never invokes `--force`
    or `--force-with-lease`.
    """
    if not _is_valid_head_sha(expected_head_sha):
        return {
            "ok": False,
            "pr": pr_number,
            "expected_head_sha": expected_head_sha,
            "attempts": 0,
            "status": "invalid_head_sha",
            "error": f"Invalid expected_head_sha: {expected_head_sha!r}",
        }
    if not repo:
        return {
            "ok": False,
            "pr": pr_number,
            "expected_head_sha": expected_head_sha,
            "attempts": 0,
            "status": "missing_repo",
            "error": "repo (owner/name) is required for update-branch CAS",
        }
    try:
        owner, repo_name = _split_repo_owner_name(repo)
    except ValueError as exc:
        return {
            "ok": False,
            "pr": pr_number,
            "expected_head_sha": expected_head_sha,
            "attempts": 0,
            "status": "invalid_repo",
            "error": str(exc),
        }

    exec_runner: CommandRunner = runner or _default_runner
    endpoint = f"/repos/{owner}/{repo_name}/pulls/{pr_number}/update-branch"
    cmd = [
        "gh",
        "api",
        "-X",
        "PUT",
        endpoint,
        "-f",
        f"expected_head_sha={expected_head_sha}",
    ]

    attempts_cap = max(1, int(max_attempts))
    last_error = ""
    for attempt in range(1, attempts_cap + 1):
        res = _invoke_gh_cmd_with_backoff(
            cmd,
            exec_runner,
            timeout=DEFAULT_GH_TIMEOUT,
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )
        if res.returncode == 0:
            return {
                "ok": True,
                "pr": pr_number,
                "expected_head_sha": expected_head_sha,
                "attempts": attempt,
                "status": "updated",
                "endpoint": endpoint,
                "error": None,
            }
        last_error = (res.stderr or res.stdout or f"gh api exited {res.returncode}").strip()
        if "422" in last_error or "expected head sha" in last_error.lower():
            return {
                "ok": False,
                "pr": pr_number,
                "expected_head_sha": expected_head_sha,
                "attempts": attempt,
                "status": "cas_mismatch",
                "endpoint": endpoint,
                "error": last_error,
            }

    return {
        "ok": False,
        "pr": pr_number,
        "expected_head_sha": expected_head_sha,
        "attempts": attempts_cap,
        "status": "failed",
        "endpoint": endpoint,
        "error": last_error,
    }


def _check_rollup_entry(entry: dict[str, Any]) -> tuple[bool, str]:
    """Return (is_ok, reason) for a single statusCheckRollup item."""
    name = str(entry.get("name") or entry.get("context") or "unknown")
    status = str(entry.get("status") or "").upper()
    conclusion = str(entry.get("conclusion") or "").upper()
    state = str(entry.get("state") or "").upper()

    if status:
        if status != "COMPLETED":
            return False, f"{name}:status={status}"
        if conclusion not in SUCCESS_CONCLUSIONS:
            return False, f"{name}:conclusion={conclusion or 'NONE'}"
        return True, ""

    if state:
        if state not in SUCCESS_CONCLUSIONS:
            return False, f"{name}:state={state}"
        return True, ""

    return False, f"{name}:missing_status"


def _classify_rollup(
    rollup: list[dict[str, Any]] | None,
) -> tuple[list[str], list[str], list[str]]:
    """Classify statusCheckRollup entries into (failing, pending, passing) names."""
    failing: list[str] = []
    pending: list[str] = []
    passing: list[str] = []
    for item in rollup or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "unknown")
        if "state" in item and "conclusion" not in item:
            state = str(item.get("state") or "").upper()
            if state in _FAILING_STATES:
                failing.append(name)
            elif state in _PENDING_STATES or not state:
                pending.append(name)
            elif state in _PASSING_STATES:
                passing.append(name)
            else:
                pending.append(name)
        else:
            status = str(item.get("status") or "").upper()
            conclusion = str(item.get("conclusion") or "").upper()
            if status != "COMPLETED":
                pending.append(name)
            elif conclusion in _FAILING_STATES:
                failing.append(name)
            elif conclusion in _PENDING_STATES or not conclusion:
                pending.append(name)
            elif conclusion in _PASSING_STATES:
                passing.append(name)
            else:
                pending.append(name)
    return failing, pending, passing


def _repo_args(repo: str | None) -> list[str]:
    return ["--repo", repo] if repo else []


def _extract_merge_sha(data: dict[str, Any]) -> str | None:
    mc = data.get("mergeCommit")
    if isinstance(mc, dict):
        oid = mc.get("oid")
        return str(oid) if oid else None
    return None


def parse_pr_list(raw: Sequence[str]) -> list[int]:
    """Parse space- and/or comma-separated PR numbers, deduplicating in order."""
    seen: set[int] = set()
    result: list[int] = []
    for token in raw:
        for part in str(token).split(","):
            s = part.strip()
            if not s:
                continue
            pr = int(s)
            if pr not in seen:
                seen.add(pr)
                result.append(pr)
    return result


def drain_prs(
    prs: list[int],
    repo: str | None = None,
    auto_merge: bool = False,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    *,
    timeout: float = DEFAULT_GH_TIMEOUT,
    sleep_fn: Callable[[float], None] | None = None,
    jitter_fn: Callable[[float], float] | None = None,
) -> dict[str, Any]:
    """Evaluate and drain a list of GitHub PR numbers in a single deterministic pass."""
    run = runner or _default_drain_runner
    repo_flags = _repo_args(repo)

    buckets: dict[str, list[dict[str, Any]]] = {
        "MERGED": [],
        "IN_PROGRESS": [],
        "FAILED": [],
        "BLOCKED": [],
    }
    pr_records: list[dict[str, Any]] = []

    for pr in prs:
        view_cmd = [
            "gh",
            "pr",
            "view",
            str(pr),
            *repo_flags,
            "--json",
            "number,state,isDraft,mergeable,mergeStateStatus,statusCheckRollup,headRefOid,mergeCommit",
        ]
        proc = _invoke_drain_runner_with_backoff(
            view_cmd,
            run,
            timeout=timeout,
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )
        if proc.returncode != 0:
            reason = (proc.stderr or proc.stdout or f"gh pr view exited {proc.returncode}").strip()
            rec: dict[str, Any] = {"pr": pr, "category": "BLOCKED", "reason": reason}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        try:
            data = json.loads(proc.stdout or "")
        except json.JSONDecodeError as exc:
            rec = {"pr": pr, "category": "BLOCKED", "reason": f"invalid JSON from gh pr view: {exc}"}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        state = str(data.get("state") or "").upper()
        is_draft = bool(data.get("isDraft"))
        mergeable = str(data.get("mergeable") or "").upper()
        merge_state = str(data.get("mergeStateStatus") or "").upper()
        head_sha = data.get("headRefOid")

        if state == "MERGED":
            rec = {
                "pr": pr,
                "category": "MERGED",
                "action": "already_merged",
                "merge_sha": _extract_merge_sha(data),
                "head_sha": head_sha,
            }
            buckets["MERGED"].append(rec)
            pr_records.append(rec)
            continue

        if state == "CLOSED":
            rec = {"pr": pr, "category": "BLOCKED", "reason": "PR is closed", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if is_draft:
            rec = {"pr": pr, "category": "BLOCKED", "reason": "PR is draft", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if mergeable == "CONFLICTING" or merge_state == "DIRTY":
            rec = {"pr": pr, "category": "BLOCKED", "reason": "merge conflicts", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        failing, pending, _passing = _classify_rollup(data.get("statusCheckRollup"))

        if failing:
            rec = {
                "pr": pr,
                "category": "FAILED",
                "failing_checks": failing,
                "head_sha": head_sha,
            }
            buckets["FAILED"].append(rec)
            pr_records.append(rec)
            continue

        if pending:
            rec = {
                "pr": pr,
                "category": "IN_PROGRESS",
                "pending_checks": pending,
                "head_sha": head_sha,
            }
            if auto_merge:
                if dry_run:
                    rec["action"] = "dry_run_auto_merge"
                else:
                    if not head_sha:
                        rec = {
                            "pr": pr,
                            "category": "BLOCKED",
                            "reason": "missing headRefOid",
                            "head_sha": head_sha,
                        }
                        buckets["BLOCKED"].append(rec)
                        pr_records.append(rec)
                        continue
                    am_cmd = [
                        "gh",
                        "pr",
                        "merge",
                        str(pr),
                        "--auto",
                        "--squash",
                        "--match-head-commit",
                        str(head_sha),
                        *repo_flags,
                    ]
                    am_proc = _invoke_drain_runner_with_backoff(
                        am_cmd,
                        run,
                        timeout=timeout,
                        sleep_fn=sleep_fn,
                        jitter_fn=jitter_fn,
                    )
                    if am_proc.returncode == 0:
                        rec["auto_merge_enabled"] = True
                    else:
                        rec["auto_merge_enabled"] = False
                        rec["auto_merge_error"] = (
                            am_proc.stderr
                            or am_proc.stdout
                            or f"gh pr merge --auto exited {am_proc.returncode}"
                        ).strip()
            buckets["IN_PROGRESS"].append(rec)
            pr_records.append(rec)
            continue

        if merge_state == "BLOCKED":
            rec = {"pr": pr, "category": "BLOCKED", "reason": "mergeStateStatus=BLOCKED", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if mergeable == "UNKNOWN" and merge_state not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
            rec = {"pr": pr, "category": "BLOCKED", "reason": "mergeability UNKNOWN", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if dry_run:
            rec = {
                "pr": pr,
                "category": "MERGED",
                "action": "dry_run_merge",
                "merge_sha": None,
                "dry_run": True,
                "head_sha": head_sha,
            }
            buckets["MERGED"].append(rec)
            pr_records.append(rec)
            continue

        if not head_sha:
            rec = {"pr": pr, "category": "BLOCKED", "reason": "missing headRefOid", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        merge_cmd = [
            "gh",
            "pr",
            "merge",
            str(pr),
            "--squash",
            "--match-head-commit",
            str(head_sha),
            *repo_flags,
        ]
        merge_proc = _invoke_drain_runner_with_backoff(
            merge_cmd,
            run,
            timeout=timeout,
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )
        if merge_proc.returncode != 0:
            reason = (
                merge_proc.stderr
                or merge_proc.stdout
                or f"gh pr merge exited {merge_proc.returncode}"
            ).strip()
            rec = {"pr": pr, "category": "BLOCKED", "reason": reason, "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        post_state = "UNKNOWN"
        merge_sha: str | None = None
        sha_proc = _invoke_drain_runner_with_backoff(
            ["gh", "pr", "view", str(pr), *repo_flags, "--json", "state,mergeCommit"],
            run,
            timeout=timeout,
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )
        if sha_proc.returncode == 0:
            try:
                sha_data = json.loads(sha_proc.stdout or "")
                post_state = str(sha_data.get("state") or "UNKNOWN").upper()
                merge_sha = _extract_merge_sha(sha_data)
            except json.JSONDecodeError:
                post_state = "UNKNOWN"
                merge_sha = None

        if post_state == "MERGED":
            rec = {
                "pr": pr,
                "category": "MERGED",
                "action": "merged",
                "merge_sha": merge_sha,
                "head_sha": head_sha,
            }
            buckets["MERGED"].append(rec)
            pr_records.append(rec)
        else:
            rec = {
                "pr": pr,
                "category": "IN_PROGRESS",
                "reason": f"merge command succeeded but state={post_state}",
                "merge_sha": merge_sha,
                "head_sha": head_sha,
            }
            buckets["IN_PROGRESS"].append(rec)
            pr_records.append(rec)

    counts = {k: len(v) for k, v in buckets.items()}
    return {
        "schema_version": "1.0",
        "repo": repo,
        "dry_run": dry_run,
        "auto_merge": auto_merge,
        "prs": pr_records,
        "MERGED": buckets["MERGED"],
        "IN_PROGRESS": buckets["IN_PROGRESS"],
        "FAILED": buckets["FAILED"],
        "BLOCKED": buckets["BLOCKED"],
        "counts": counts,
    }


drain_queue = drain_prs


def _has_receipt(pr_data: dict[str, Any], receipt: str) -> bool:
    head_sha = str(pr_data.get("headRefOid") or "")
    if not _is_valid_head_sha(head_sha):
        return False

    receipts = pr_data.get("receipts")
    if isinstance(receipts, dict):
        val = receipts.get(receipt)
        if isinstance(val, dict):
            status = str(val.get("status") or val.get("result") or "").strip().upper()
            bound_sha = str(val.get("head_sha") or val.get("sha") or "")
            if status in {"PASS", "PASSED", "OK", "TRUE"} and bound_sha and (
                bound_sha == head_sha or head_sha.startswith(bound_sha)
            ):
                return True
        elif pr_data.get("receipts_head_sha") == head_sha:
            if isinstance(val, bool) and val:
                return True
            if isinstance(val, str) and val.strip().upper() in {"PASS", "PASSED", "OK", "TRUE"}:
                return True

    for entry in pr_data.get("statusCheckRollup") or []:
        name = str(entry.get("name") or entry.get("context") or "").strip()
        if name == receipt or name == f"receipt:{receipt}":
            ok, _ = _check_rollup_entry(entry)
            if ok:
                return True

    body = str(pr_data.get("body") or "")
    pattern = re.compile(
        rf"(?im)^\s*{re.escape(receipt)}\s*[:=]\s*(?:PASS|PASSED|OK|TRUE)\b[^\n]*\bsha\s*[:=]\s*([0-9a-fA-F]{{7,64}})\b"
    )
    for match in pattern.finditer(body):
        pinned_sha = match.group(1)
        if pinned_sha == head_sha or head_sha.startswith(pinned_sha):
            return True
    return False


@dataclass
class PREvaluation:
    """Evaluation result for a single PR candidate."""

    number: int
    head_sha: str
    mergeable: str
    ready: bool
    reasons: list[str] = field(default_factory=list)
    files: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "head_sha": self.head_sha,
            "mergeable": self.mergeable,
            "ready": self.ready,
            "reasons": list(self.reasons),
            "files": sorted(self.files),
        }


class AutopilotEngine:
    """Zero-token streaming PR state machine with TrainGraph and CAS auto-rebase."""

    def __init__(
        self,
        *,
        repo: str | None = None,
        pr_numbers: list[int] | None = None,
        branch_prefix: str | None = None,
        expected_shas: dict[int, str] | None = None,
        required_receipts: list[str] | None = None,
        require_checks: bool = True,
        dry_run: bool = True,
        interval: float = 0.0,
        max_cycles: int | None = None,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
        max_bisect_depth: int = DEFAULT_MAX_BISECT_DEPTH,
        max_rebase_attempts: int = DEFAULT_MAX_REBASE_ATTEMPTS,
        auto_rebase: bool = False,
        ast_merge_driver: str = "off",
        repo_dir: str | Path | None = None,
        phase4_gate_runner: Callable[..., Any] | None = None,
        friction_radar: bool = False,
        ops_dir: str | Path | None = None,
        red_pr_threshold_s: float = 120.0,
        green_pr_threshold_s: float = 300.0,
        gh_timeout: float = DEFAULT_GH_TIMEOUT,
        runner: CommandRunner | None = None,
        gh_runner: CommandRunner | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        jitter_fn: Callable[[float], float] | None = None,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.repo = repo
        self.pr_numbers = list(pr_numbers) if pr_numbers is not None else None
        self.branch_prefix = branch_prefix
        self.expected_shas = dict(expected_shas or {})
        self.required_receipts = list(required_receipts or [])
        self.require_checks = require_checks
        self.dry_run = dry_run
        self.interval = interval
        self.max_cycles = max_cycles
        self.max_batch_size = max(1, int(max_batch_size))
        self.max_bisect_depth = max(0, int(max_bisect_depth))
        self.max_rebase_attempts = max(1, int(max_rebase_attempts))
        self.auto_rebase = auto_rebase
        self.ast_merge_driver = normalize_ast_merge_driver(ast_merge_driver)
        self.repo_dir = Path(repo_dir) if repo_dir is not None else None
        self.phase4_gate_runner = phase4_gate_runner
        self.friction_radar = friction_radar
        self.ops_dir = ops_dir
        self.red_pr_threshold_s = float(red_pr_threshold_s)
        self.green_pr_threshold_s = float(green_pr_threshold_s)
        self.gh_timeout = gh_timeout
        self.runner: CommandRunner = gh_runner or runner or _default_runner
        self.sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self.jitter_fn = jitter_fn
        self.event_sink = event_sink

    def _emit(self, event: dict[str, Any]) -> dict[str, Any]:
        payload = {"ts": _utc_now_iso(), **event}
        if self.event_sink is not None:
            self.event_sink(payload)
        return payload

    def _gh(
        self,
        args: list[str],
        *,
        on_rate_limit: Callable[[], None] | None = None,
    ) -> CommandResult:
        cmd = ["gh", *args]
        if self.repo and "--repo" not in args and (not args or args[0] != "api"):
            cmd.extend(["--repo", self.repo])
        return _invoke_gh_cmd_with_backoff(
            cmd,
            self.runner,
            timeout=self.gh_timeout,
            sleep_fn=self.sleep_fn,
            jitter_fn=self.jitter_fn,
            on_rate_limit=on_rate_limit,
        )

    @staticmethod
    def _normalize_graphql_pr(node: dict[str, Any]) -> dict[str, Any]:
        raw_files = (node.get("files") or {}).get("nodes") or []
        files = [
            {"path": str(item["path"])}
            for item in raw_files
            if isinstance(item, dict) and item.get("path")
        ]
        rollup: list[dict[str, Any]] = []
        commit_nodes = (node.get("commits") or {}).get("nodes") or []
        if commit_nodes and isinstance(commit_nodes[-1], dict):
            commit_obj = commit_nodes[-1].get("commit") or {}
            ctx_nodes = (
                (commit_obj.get("statusCheckRollup") or {})
                .get("contexts", {})
                .get("nodes")
                or []
            )
            for ctx in ctx_nodes:
                if not isinstance(ctx, dict):
                    continue
                if "context" in ctx and "conclusion" not in ctx:
                    entry: dict[str, Any] = {
                        "context": ctx.get("context"),
                        "state": ctx.get("state"),
                    }
                    if ctx.get("targetUrl"):
                        entry["targetUrl"] = ctx["targetUrl"]
                    if ctx.get("createdAt"):
                        entry["createdAt"] = ctx["createdAt"]
                    rollup.append(entry)
                else:
                    entry = {
                        "name": ctx.get("name"),
                        "status": ctx.get("status"),
                        "conclusion": ctx.get("conclusion"),
                    }
                    if ctx.get("detailsUrl"):
                        entry["detailsUrl"] = ctx["detailsUrl"]
                    if ctx.get("completedAt"):
                        entry["completedAt"] = ctx["completedAt"]
                    rollup.append(entry)

        normalized: dict[str, Any] = {
            "number": int(node["number"]),
            "headRefOid": node.get("headRefOid") or "",
            "headRefName": node.get("headRefName") or "",
            "isDraft": bool(node.get("isDraft")),
            "mergeable": node.get("mergeable") or "UNKNOWN",
            "mergeStateStatus": node.get("mergeStateStatus") or "",
            "statusCheckRollup": rollup,
            "files": files,
            "body": node.get("body") or "",
            "state": node.get("state") or "OPEN",
        }
        if "updatedAt" in node:
            normalized["updatedAt"] = node["updatedAt"]
        if "createdAt" in node:
            normalized["createdAt"] = node["createdAt"]
        return normalized

    def _fetch_prs_batched_graphql(self, pr_nums: list[int]) -> list[dict[str, Any]] | None:
        if not self.repo or len(pr_nums) <= 1:
            return None
        try:
            owner, repo_name = _split_repo_owner_name(self.repo)
        except ValueError:
            return None

        extra_fields = " updatedAt createdAt" if self.friction_radar else ""
        pr_selection = (
            "number headRefOid headRefName isDraft mergeable mergeStateStatus body state"
            f"{extra_fields} "
            "files(first: 100) { nodes { path } } "
            "commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes { "
            "__typename "
            "... on CheckRun { name status conclusion detailsUrl completedAt } "
            "... on StatusContext { context state targetUrl createdAt } "
            "} } } } } }"
        )
        aliases = "\n".join(
            f"pr_{num}: pullRequest(number: {num}) {{ {pr_selection} }}"
            for num in pr_nums
        )
        owner_json = json.dumps(owner)
        name_json = json.dumps(repo_name)
        query = f"query {{ repository(owner: {owner_json}, name: {name_json}) {{\n{aliases}\n}} }}"
        res = self._gh(["api", "graphql", "-f", f"query={query}"])
        if res.returncode != 0:
            return None
        try:
            payload = json.loads(res.stdout or "")
        except json.JSONDecodeError:
            return None
        repo_data = (payload.get("data") or {}).get("repository")
        if not isinstance(repo_data, dict):
            return None

        results: list[dict[str, Any]] = []
        for num in pr_nums:
            node = repo_data.get(f"pr_{num}")
            if not isinstance(node, dict) or "number" not in node:
                return None
            results.append(self._normalize_graphql_pr(node))
        return results

    def fetch_candidate_prs(self) -> list[dict[str, Any]]:
        fields = "number,headRefOid,headRefName,isDraft,mergeable,mergeStateStatus,statusCheckRollup,files,body,state"
        if self.friction_radar:
            fields += ",updatedAt,createdAt"
        if self.pr_numbers:
            pr_nums = list(self.pr_numbers)
            if len(pr_nums) > 1 and self.repo:
                batched = self._fetch_prs_batched_graphql(pr_nums)
                if batched is not None:
                    return batched

            if len(pr_nums) == 1:
                res = self._gh(["pr", "view", str(pr_nums[0]), "--json", fields])
                if res.returncode != 0:
                    raise RuntimeError(f"gh pr view {pr_nums[0]} failed: {res.stderr.strip()}")
                return [json.loads(res.stdout)]

            # Adaptive AIMD rate-limit-governed dynamic concurrency (zero static worker cap).
            lock = threading.Lock()
            window = len(pr_nums)
            rate_limited_in_wave = False

            def _on_rate_limit() -> None:
                nonlocal window, rate_limited_in_wave
                with lock:
                    rate_limited_in_wave = True
                    window = max(1, window // 2)

            def _fetch_one(num: int) -> dict[str, Any]:
                res = self._gh(
                    ["pr", "view", str(num), "--json", fields],
                    on_rate_limit=_on_rate_limit,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"gh pr view {num} failed: {res.stderr.strip()}")
                return json.loads(res.stdout)

            results: list[dict[str, Any]] = []
            idx = 0
            total = len(pr_nums)
            while idx < total:
                with lock:
                    cur_window = max(1, window)
                    rate_limited_in_wave = False
                batch = pr_nums[idx : idx + cur_window]
                if len(batch) == 1:
                    results.append(_fetch_one(batch[0]))
                else:
                    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                        results.extend(list(pool.map(_fetch_one, batch)))
                idx += len(batch)
                with lock:
                    if not rate_limited_in_wave and window < total:
                        window = min(total, window + 1)
            return results

        res = self._gh(["pr", "list", "--state", "open", "--json", fields])
        if res.returncode != 0:
            raise RuntimeError(f"gh pr list failed: {res.stderr.strip()}")
        all_prs: list[dict[str, Any]] = json.loads(res.stdout)
        if self.branch_prefix:
            return [
                pr for pr in all_prs
                if str(pr.get("headRefName") or "").startswith(self.branch_prefix)
            ]
        return all_prs

    @staticmethod
    def compute_overlap_matrix(prs: list[dict[str, Any]]) -> dict[int, list[int]]:
        return TrainGraph(prs).overlap_matrix()

    def build_train_graph(self, prs: list[dict[str, Any]]) -> TrainGraph:
        return TrainGraph(prs)

    def rebase_pr_cas(self, pr_number: int, expected_head_sha: str) -> dict[str, Any]:
        return update_branch_cas(
            pr_number,
            expected_head_sha,
            repo=self.repo,
            runner=self.runner,
            max_attempts=self.max_rebase_attempts,
            sleep_fn=self.sleep_fn,
            jitter_fn=self.jitter_fn,
        )

    def evaluate_pr(
        self,
        pr_data: dict[str, Any],
        *,
        expected_sha: str | None = None,
        overlapping_prs: list[int] | None = None,
    ) -> PREvaluation:
        num = int(pr_data["number"])
        head_sha = str(pr_data.get("headRefOid") or "")
        mergeable = str(pr_data.get("mergeable") or "UNKNOWN")
        merge_state = str(pr_data.get("mergeStateStatus") or "").upper()
        reasons: list[str] = []

        if bool(pr_data.get("isDraft")):
            reasons.append("PR_IS_DRAFT")

        if not _is_valid_head_sha(head_sha):
            reasons.append("missing_head_sha" if not head_sha else f"invalid_head_sha:{head_sha}")

        if expected_sha and head_sha != expected_sha:
            reasons.append(f"stale_sha:expected={expected_sha},actual={head_sha}")

        if mergeable != "MERGEABLE":
            reasons.append(f"not_mergeable:{mergeable}")

        if merge_state == "DIRTY":
            reasons.append("merge_state:DIRTY")

        files_ok, files_reason = _has_complete_file_evidence(pr_data)
        if not files_ok and files_reason:
            reasons.append(files_reason)

        rollup = pr_data.get("statusCheckRollup") or []
        if self.require_checks and not rollup:
            reasons.append("missing_checks")
        for entry in rollup:
            ok, reason = _check_rollup_entry(entry)
            if not ok:
                reasons.append(f"check_failed:{reason}")

        if overlapping_prs:
            reasons.append(f"file_overlap:{','.join(str(x) for x in sorted(overlapping_prs))}")

        for receipt in self.required_receipts:
            if not _has_receipt(pr_data, receipt):
                reasons.append(f"missing_receipt:{receipt}")

        return PREvaluation(
            number=num,
            head_sha=head_sha,
            mergeable=mergeable,
            ready=len(reasons) == 0,
            reasons=reasons,
            files=_parse_pr_files(pr_data),
        )

    def run_cycle(self) -> list[dict[str, Any]]:
        prs = self.fetch_candidate_prs()
        graph = TrainGraph(prs)
        overlaps = graph.overlap_matrix()
        coupled_batches = graph.coupled_batches(max_batch_size=self.max_batch_size)
        events: list[dict[str, Any]] = []

        # Emit coupled batch metadata for components with |C| >= 2.
        coupled_pr_set: set[int] = set()
        for batch in coupled_batches:
            coupled_pr_set.update(batch)

        for pr in prs:
            num = int(pr["number"])
            merge_state = str(pr.get("mergeStateStatus") or "").upper()
            head_sha = str(pr.get("headRefOid") or "")

            if (
                self.auto_rebase
                and not self.dry_run
                and merge_state == "BEHIND"
                and _is_valid_head_sha(head_sha)
                and num not in coupled_pr_set
            ):
                rebase_res = self.rebase_pr_cas(num, head_sha)
                events.append(
                    self._emit(
                        {
                            "event": "PR_REBASE_CAS" if rebase_res["ok"] else "PR_REBASE_FAILED",
                            "pr": num,
                            "head_sha": head_sha,
                            "result": rebase_res,
                        }
                    )
                )
                continue

            ev = self.evaluate_pr(
                pr,
                expected_sha=self.expected_shas.get(num),
                overlapping_prs=overlaps.get(num),
            )
            if not ev.ready:
                events.append(
                    self._emit(
                        {
                            "event": "PR_BLOCKED",
                            "pr": num,
                            "head_sha": ev.head_sha,
                            "reasons": ev.reasons,
                        }
                    )
                )
                continue

            if self.dry_run:
                events.append(
                    self._emit(
                        {
                            "event": "PR_READY_DRY_RUN",
                            "pr": num,
                            "head_sha": ev.head_sha,
                        }
                    )
                )
                continue

            if not _is_valid_head_sha(ev.head_sha):
                events.append(
                    self._emit(
                        {
                            "event": "PR_BLOCKED",
                            "pr": num,
                            "head_sha": ev.head_sha,
                            "reasons": ["invalid_head_sha"],
                        }
                    )
                )
                continue

            if self.ast_merge_driver != "off" and (
                self.phase4_gate_runner is not None or self.repo_dir is not None
            ):
                gate_root = self.repo_dir or Path(".")
                if self.phase4_gate_runner is not None:
                    p4_raw = self.phase4_gate_runner(gate_root, sorted(ev.files))
                else:
                    p4_raw = run_phase4_semantic_gate(gate_root, sorted(ev.files))
                if hasattr(p4_raw, "passed"):
                    p4_passed = bool(p4_raw.passed)
                    p4_dict = p4_raw.to_dict() if hasattr(p4_raw, "to_dict") else {}
                    repair_packet = getattr(p4_raw, "repair_packet", None)
                elif isinstance(p4_raw, dict):
                    p4_passed = bool(p4_raw.get("passed"))
                    p4_dict = p4_raw
                    repair_packet = p4_raw.get("repair_packet")
                else:
                    p4_passed = False
                    p4_dict = {"verdict": "REJECT_ROUTE_TO_REPAIR"}
                    repair_packet = {"verdict": "REJECT_ROUTE_TO_REPAIR", "error": "Invalid gate result"}

                if not p4_passed:
                    events.append(
                        self._emit(
                            {
                                "event": "PR_PHASE4_SEMANTIC_GATE_FAILED",
                                "pr": num,
                                "head_sha": ev.head_sha,
                                "verdict": p4_dict.get("verdict", "REJECT_ROUTE_TO_REPAIR"),
                                "phase4_result": p4_dict,
                                "repair_packet": repair_packet,
                            }
                        )
                    )
                    events.append(
                        self._emit(
                            {
                                "event": "PR_ROUTED_TO_REPAIR",
                                "pr": num,
                                "head_sha": ev.head_sha,
                                "repair_packet": repair_packet,
                            }
                        )
                    )
                    continue

            # Immediate disjoint singleton stream-merge: merge all ready singletons
            # in the same cycle without a 1-merge break or inter-merge sleep.
            res = self._gh(
                [
                    "pr",
                    "merge",
                    str(num),
                    "--squash",
                    "--delete-branch",
                    "--match-head-commit",
                    ev.head_sha,
                ]
            )
            if res.returncode == 0:
                events.append(
                    self._emit(
                        {
                            "event": "PR_MERGED",
                            "pr": num,
                            "head_sha": ev.head_sha,
                        }
                    )
                )
            else:
                events.append(
                    self._emit(
                        {
                            "event": "PR_MERGE_FAILED",
                            "pr": num,
                            "head_sha": ev.head_sha,
                            "error": res.stderr.strip() or res.stdout.strip(),
                        }
                    )
                )
        if self.friction_radar:
            signals = evaluate_pr_friction_signals(
                prs,
                red_pr_threshold_s=self.red_pr_threshold_s,
                green_pr_threshold_s=self.green_pr_threshold_s,
                ops_dir=self.ops_dir,
            )
            for item in signals["red_pr_stalled"]:
                events.append(
                    self._emit(
                        {
                            "event": "FRICTION_RED_PR_STALLED",
                            **item,
                        }
                    )
                )
            for item in signals["green_pr_starved"]:
                events.append(
                    self._emit(
                        {
                            "event": "FRICTION_GREEN_PR_STARVED",
                            **item,
                            "signal": "MERGE_STARVATION",
                        }
                    )
                )
        return events

    def run(self, *, once: bool = False) -> list[dict[str, Any]]:
        limit = 1 if once else self.max_cycles
        all_events: list[dict[str, Any]] = []
        cycle = 0
        while limit is None or cycle < limit:
            cycle += 1
            all_events.extend(self.run_cycle())
            if limit is not None and cycle >= limit:
                break
            if self.interval > 0:
                self.sleep_fn(self.interval)
        return all_events

    def run_convergence_proof(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Run the 6-stage autonomous release-train convergence proof verifier."""
        from fractalpus.release_train.autonomous_convergence_proof import (
            verify_autonomous_convergence,
        )

        report = verify_autonomous_convergence(spec)
        return report.to_dict()


def _extract_run_id(details_url: str) -> str | None:
    match = re.search(r"/actions/runs/(\d+)", details_url or "")
    return match.group(1) if match else None


_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{10,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._-]+\b", re.IGNORECASE), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`]+"), "<USER_HOME>"),
    (re.compile(r"[A-Za-z]:\\[^\s\"'`]+"), "<LOCAL_PATH>"),
    (re.compile(r"/(?:home|Users)/[^/\s\"'`]+"), "<USER_HOME>"),
]


def _sanitize_diagnostic_text(text: str) -> str:
    sanitized = text
    for pattern, replacement in _SECRET_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


def _parse_failed_log(log_text: str) -> tuple[list[str], list[str], list[str]]:
    failed_nodeids: list[str] = []
    error_lines: list[str] = []
    affected_files: set[str] = set()

    for line in log_text.splitlines():
        stripped = _sanitize_diagnostic_text(line.strip())
        m_failed = re.search(r"\bFAILED\s+([^\s]+)", stripped)
        if m_failed:
            nodeid = m_failed.group(1)
            if nodeid not in failed_nodeids:
                failed_nodeids.append(nodeid)
            file_part = nodeid.split("::", 1)[0]
            if file_part:
                affected_files.add(file_part)

        if (
            any(
                tok in stripped
                for tok in ("AssertionError", "Exception:", "Error:", "Traceback (most recent call last)")
            )
            and stripped not in error_lines
        ):
            error_lines.append(stripped)

        m_tb = re.search(r'File "([^"]+)", line \d+', stripped)
        if m_tb:
            affected_files.add(m_tb.group(1))

    return failed_nodeids, error_lines, sorted(affected_files)


def diagnose_failed_pr(
    pr_number: int,
    *,
    repo: str | None = None,
    output_dir: str | Path | None = None,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    jitter_fn: Callable[[float], float] | None = None,
) -> dict[str, Any]:
    """Fetch failed CI job logs for a PR and emit structured diagnosis + sniper brief."""
    exec_runner: CommandRunner = gh_runner or runner or _default_runner
    view_cmd = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "number,headRefOid,headRefName,statusCheckRollup",
    ]
    if repo:
        view_cmd.extend(["--repo", repo])

    view_res = _invoke_gh_cmd_with_backoff(
        view_cmd,
        exec_runner,
        timeout=DEFAULT_GH_TIMEOUT,
        sleep_fn=sleep_fn,
        jitter_fn=jitter_fn,
    )
    if view_res.returncode != 0:
        raise RuntimeError(f"gh pr view {pr_number} failed: {view_res.stderr.strip()}")
    pr_data = json.loads(view_res.stdout)

    failed_checks: list[dict[str, Any]] = []
    run_ids: list[str] = []
    for entry in pr_data.get("statusCheckRollup") or []:
        conclusion = str(entry.get("conclusion") or "").upper()
        state = str(entry.get("state") or "").upper()
        if conclusion in FAILURE_CONCLUSIONS or state in {"FAILURE", "ERROR"}:
            run_id = _extract_run_id(str(entry.get("detailsUrl") or ""))
            failed_checks.append(
                {
                    "name": entry.get("name") or entry.get("context") or "unknown",
                    "conclusion": conclusion or state,
                    "run_id": run_id,
                }
            )
            if run_id and run_id not in run_ids:
                run_ids.append(run_id)

    combined_logs: list[str] = []
    for run_id in run_ids:
        log_cmd = ["gh", "run", "view", run_id, "--log-failed"]
        if repo:
            log_cmd.extend(["--repo", repo])
        log_res = _invoke_gh_cmd_with_backoff(
            log_cmd,
            exec_runner,
            timeout=DEFAULT_GH_TIMEOUT,
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )
        if log_res.returncode == 0 and log_res.stdout:
            combined_logs.append(log_res.stdout)

    failed_nodeids, error_lines, affected_files = _parse_failed_log("\n".join(combined_logs))
    diagnosis: dict[str, Any] = {
        "pr_number": int(pr_data.get("number", pr_number)),
        "head_ref": pr_data.get("headRefName"),
        "head_sha": pr_data.get("headRefOid"),
        "failed_checks": failed_checks,
        "run_ids": run_ids,
        "failed_nodeids": failed_nodeids,
        "error_lines": error_lines,
        "affected_files": affected_files,
    }

    if output_dir is not None:
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            out_path / "diagnosis.json",
            json.dumps(diagnosis, indent=2) + "\n",
        )
        brief_lines = [
            f"# Sniper Brief: PR #{diagnosis['pr_number']}",
            "",
            f"- **Head Ref:** `{diagnosis['head_ref']}`",
            f"- **Head SHA:** `{diagnosis['head_sha']}`",
            f"- **Failed Checks:** {', '.join(c['name'] for c in failed_checks) or 'none'}",
            "",
            "## Failed NodeIDs",
            *[f"- `{nid}`" for nid in failed_nodeids],
            "",
            "## Error Lines",
            *[f"- `{err}`" for err in error_lines],
            "",
            "## Affected Files",
            *[f"- `{path}`" for path in affected_files],
            "",
        ]
        _atomic_write_text(
            out_path / "sniper_brief.md",
            "\n".join(brief_lines),
        )

    return diagnosis


def _validate_git_ref(ref: str) -> str:
    if not ref or not isinstance(ref, str):
        raise ValueError("Git ref must be a non-empty string")
    if ref.startswith("-"):
        raise ValueError(f"Git ref must not start with '-': {ref!r}")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in ref):
        raise ValueError(f"Git ref contains invalid control or whitespace characters: {ref!r}")
    if ".." in ref or "@{" in ref or "//" in ref or ref.endswith((".", "/")):
        raise ValueError(f"Git ref contains invalid sequence: {ref!r}")
    if any(ch in ref for ch in ("~", "^", ":", "?", "*", "[", "\\")):
        raise ValueError(f"Git ref contains forbidden character: {ref!r}")
    return ref


def _normalize_speculative_ref(target_ref: str) -> str:
    ref = _validate_git_ref(target_ref)
    if ref.startswith("speculative/"):
        ref = f"refs/heads/{ref}"
    if not ref.startswith("refs/heads/speculative/") or len(ref) <= len("refs/heads/speculative/"):
        raise ValueError(
            f"Speculative target_ref must be under refs/heads/speculative/: {target_ref!r}"
        )
    return ref


def build_speculative_stack(
    base_ref: str,
    branches: list[str],
    *,
    target_ref: str = "refs/heads/speculative/next",
    repo_dir: str | Path = ".",
    runner: CommandRunner | None = None,
    ast_merge_driver: str = "off",
    phase4_gate_runner: Callable[..., Any] | None = None,
    run_lint_type: bool = True,
    run_cone_tests: bool = True,
) -> dict[str, Any]:
    """Build a throwaway speculative integration ref in an isolated temp worktree."""
    exec_runner: CommandRunner = runner or _default_runner
    repo_str = str(repo_dir)
    merged: list[str] = []

    try:
        _validate_git_ref(base_ref)
        for branch in branches:
            _validate_git_ref(branch)
        normalized_target = _normalize_speculative_ref(target_ref)
        driver = normalize_ast_merge_driver(ast_merge_driver)
    except ValueError as exc:
        return {
            "ok": False,
            "base_ref": base_ref,
            "target_ref": target_ref,
            "merged": merged,
            "failed_branch": None,
            "error": str(exc),
        }

    tmp_dir = tempfile.mkdtemp(prefix="fractalpus_spec_")
    result: dict[str, Any] = {
        "ok": False,
        "base_ref": base_ref,
        "target_ref": normalized_target,
        "merged": merged,
        "failed_branch": None,
        "ast_merge_driver": driver,
    }

    try:
        add_res = exec_runner(
            ["git", "worktree", "add", "--detach", tmp_dir, base_ref],
            repo_str,
        )
        if add_res.returncode != 0:
            result["error"] = add_res.stderr.strip() or add_res.stdout.strip()
            return result

        base_head_res = exec_runner(["git", "rev-parse", "HEAD"], tmp_dir)
        base_head_sha = base_head_res.stdout.strip() if base_head_res.returncode == 0 else base_ref

        for branch in branches:
            pre_res = exec_runner(["git", "rev-parse", "HEAD"], tmp_dir)
            pre_sha = pre_res.stdout.strip() if pre_res.returncode == 0 else base_head_sha

            merge_res = exec_runner(
                ["git", "merge", "--no-ff", "--no-edit", branch],
                tmp_dir,
            )
            if merge_res.returncode != 0:
                if driver == "off":
                    exec_runner(["git", "merge", "--abort"], tmp_dir)
                    result["failed_branch"] = branch
                    result["error"] = merge_res.stderr.strip() or merge_res.stdout.strip()
                    return result

                # Attempt semistructured AST merge for conflicted files + mandatory Phase-4 gate
                unmerged_res = exec_runner(
                    ["git", "diff", "--name-only", "--diff-filter=U"],
                    tmp_dir,
                )
                conflict_files = [
                    line.strip()
                    for line in (unmerged_res.stdout or "").splitlines()
                    if line.strip()
                ]
                if not conflict_files:
                    exec_runner(["git", "merge", "--abort"], tmp_dir)
                    result["failed_branch"] = branch
                    result["verdict"] = "REJECT_MERGE_CONFLICT"
                    result["error"] = merge_res.stderr.strip() or merge_res.stdout.strip()
                    return result

                file_triples: dict[str, tuple[str, str, str]] = {}
                for rel_f in conflict_files:
                    b_res = exec_runner(["git", "show", f":1:{rel_f}"], tmp_dir)
                    o_res = exec_runner(["git", "show", f":2:{rel_f}"], tmp_dir)
                    t_res = exec_runner(["git", "show", f":3:{rel_f}"], tmp_dir)
                    file_triples[rel_f] = (
                        b_res.stdout if b_res.returncode == 0 else "",
                        o_res.stdout if o_res.returncode == 0 else "",
                        t_res.stdout if t_res.returncode == 0 else "",
                    )

                changed_set: set[str] = set(conflict_files)
                for diff_cmd in (
                    ["git", "diff", "--name-only", base_head_sha, "HEAD"],
                    ["git", "diff", "--name-only", "--cached"],
                ):
                    d_res = exec_runner(diff_cmd, tmp_dir)
                    if d_res.returncode == 0:
                        for line in (d_res.stdout or "").splitlines():
                            if line.strip():
                                changed_set.add(line.strip())

                ast_out = run_semistructured_ast_merge(
                    Path(tmp_dir),
                    file_triples,
                    driver=driver,
                    changed_files=sorted(changed_set),
                    run_lint_type=run_lint_type,
                    run_cone_tests=run_cone_tests,
                )
                if not ast_out.ok:
                    exec_runner(["git", "merge", "--abort"], tmp_dir)
                    result["failed_branch"] = branch
                    result["verdict"] = ast_out.verdict
                    result["phase4_result"] = (
                        ast_out.phase4_result.to_dict() if ast_out.phase4_result else None
                    )
                    result["repair_packet"] = ast_out.repair_packet
                    result["error"] = ast_out.error or f"AST merge failed: {ast_out.verdict}"
                    return result

                if phase4_gate_runner is not None:
                    p4_custom = phase4_gate_runner(Path(tmp_dir), sorted(changed_set))
                    p4_ok = bool(p4_custom.passed) if hasattr(p4_custom, "passed") else bool(p4_custom.get("passed"))
                    if not p4_ok:
                        exec_runner(["git", "merge", "--abort"], tmp_dir)
                        result["failed_branch"] = branch
                        result["verdict"] = "REJECT_ROUTE_TO_REPAIR"
                        result["phase4_result"] = (
                            p4_custom.to_dict() if hasattr(p4_custom, "to_dict") else p4_custom
                        )
                        result["repair_packet"] = (
                            getattr(p4_custom, "repair_packet", None)
                            if hasattr(p4_custom, "repair_packet")
                            else p4_custom.get("repair_packet")
                        )
                        result["error"] = "Phase-4 semantic verification gate rejected merge"
                        return result

                add_m_res = exec_runner(["git", "add", "--", *conflict_files], tmp_dir)
                if add_m_res.returncode != 0:
                    exec_runner(["git", "merge", "--abort"], tmp_dir)
                    result["failed_branch"] = branch
                    result["error"] = add_m_res.stderr.strip() or add_m_res.stdout.strip()
                    return result

                commit_res = exec_runner(["git", "commit", "--no-edit"], tmp_dir)
                if commit_res.returncode != 0:
                    exec_runner(["git", "merge", "--abort"], tmp_dir)
                    result["failed_branch"] = branch
                    result["error"] = commit_res.stderr.strip() or commit_res.stdout.strip()
                    return result

                if ast_out.phase4_result is not None:
                    result["phase4_result"] = ast_out.phase4_result.to_dict()
                merged.append(branch)
                continue

            # Clean textual merge: still enforce mandatory Phase-4 gate when driver != "off"
            if driver != "off":
                changed_res = exec_runner(
                    ["git", "diff", "--name-only", base_head_sha, "HEAD"],
                    tmp_dir,
                )
                changed_files = [
                    line.strip()
                    for line in (changed_res.stdout or "").splitlines()
                    if line.strip()
                ]
                if phase4_gate_runner is not None:
                    p4_raw = phase4_gate_runner(Path(tmp_dir), changed_files)
                else:
                    p4_raw = run_phase4_semantic_gate(
                        Path(tmp_dir),
                        changed_files,
                        run_lint_type=run_lint_type,
                        run_cone_tests=run_cone_tests,
                    )
                p4_ok = bool(p4_raw.passed) if hasattr(p4_raw, "passed") else bool(p4_raw.get("passed"))
                p4_dict = p4_raw.to_dict() if hasattr(p4_raw, "to_dict") else dict(p4_raw)
                result["phase4_result"] = p4_dict
                if not p4_ok:
                    exec_runner(["git", "reset", "--hard", pre_sha], tmp_dir)
                    result["failed_branch"] = branch
                    result["verdict"] = p4_dict.get("verdict", "REJECT_ROUTE_TO_REPAIR")
                    result["repair_packet"] = p4_dict.get("repair_packet")
                    result["error"] = "Phase-4 semantic verification gate rejected merge"
                    return result

            merged.append(branch)

        rev_res = exec_runner(["git", "rev-parse", "HEAD"], tmp_dir)
        if rev_res.returncode != 0:
            result["error"] = rev_res.stderr.strip()
            return result
        head_sha = rev_res.stdout.strip()

        old_rev_res = exec_runner(
            ["git", "rev-parse", "--verify", "--quiet", normalized_target],
            repo_str,
        )
        old_sha = (
            old_rev_res.stdout.strip()
            if old_rev_res.returncode == 0 and _is_valid_head_sha(old_rev_res.stdout.strip())
            else ZERO_SHA
        )

        upd_res = exec_runner(
            ["git", "update-ref", normalized_target, head_sha, old_sha],
            repo_str,
        )
        if upd_res.returncode != 0:
            result["error"] = upd_res.stderr.strip()
            return result

        result["ok"] = True
        result["head_sha"] = head_sha
        if driver != "off":
            result["verdict"] = "MERGED_VERIFIED"
        return result
    finally:
        cleanup_errors: list[str] = []
        rm_res = exec_runner(["git", "worktree", "remove", "--force", tmp_dir], repo_str)
        if rm_res.returncode != 0:
            cleanup_errors.append(
                f"git worktree remove failed: {rm_res.stderr.strip() or rm_res.stdout.strip()}"
            )
        prune_res = exec_runner(["git", "worktree", "prune"], repo_str)
        if prune_res.returncode != 0:
            cleanup_errors.append(
                f"git worktree prune failed: {prune_res.stderr.strip() or prune_res.stdout.strip()}"
            )
        try:
            if os.path.exists(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=False)
        except OSError as exc:
            cleanup_errors.append(f"rmtree failed: {exc}")

        if cleanup_errors:
            result["ok"] = False
            result["cleanup_error"] = "; ".join(cleanup_errors)
            if not result.get("error"):
                result["error"] = result["cleanup_error"]


def _parse_friction_timestamp(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _extract_pr_latest_timestamp(pr: dict[str, Any]) -> float | None:
    candidates: list[float] = []
    for key in ("updatedAt", "committedDate", "completedAt", "headCommitDate"):
        ts = _parse_friction_timestamp(pr.get(key))
        if ts is not None:
            candidates.append(ts)

    commits = pr.get("commits")
    if isinstance(commits, list) and commits:
        last_commit = commits[-1]
        if isinstance(last_commit, dict):
            ts = _parse_friction_timestamp(last_commit.get("committedDate"))
            if ts is not None:
                candidates.append(ts)
            nested_commit = last_commit.get("commit")
            if isinstance(nested_commit, dict):
                ts = _parse_friction_timestamp(nested_commit.get("committedDate"))
                if ts is not None:
                    candidates.append(ts)

    for entry in pr.get("statusCheckRollup") or []:
        if isinstance(entry, dict):
            ts = _parse_friction_timestamp(entry.get("completedAt"))
            if ts is not None:
                candidates.append(ts)

    if candidates:
        return max(candidates)
    return _parse_friction_timestamp(pr.get("createdAt"))


def evaluate_pr_friction_signals(
    prs: Sequence[dict[str, Any]],
    *,
    now_ts: float | None = None,
    red_pr_threshold_s: float = 120.0,
    green_pr_threshold_s: float = 300.0,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Evaluate open non-draft PRs for stalled red CI and starved green merges."""
    current_now = time.time() if now_ts is None else float(now_ts)
    red_threshold = float(red_pr_threshold_s)
    green_threshold = float(green_pr_threshold_s)
    red_stalled: list[dict[str, Any]] = []
    green_starved: list[dict[str, Any]] = []

    for pr in prs:
        state = str(pr.get("state") or "OPEN").upper()
        if state in {"CLOSED", "MERGED"} or bool(pr.get("isDraft")):
            continue

        latest_ts = _extract_pr_latest_timestamp(pr)
        age_s = max(0.0, current_now - latest_ts) if latest_ts is not None else None
        failing, pending, passing = _classify_rollup(pr.get("statusCheckRollup"))

        num = int(pr["number"])
        head_sha = str(pr.get("headRefOid") or "")
        branch = str(pr.get("headRefName") or "")
        mergeable = str(pr.get("mergeable") or "").upper()
        merge_state = str(pr.get("mergeStateStatus") or "").upper()

        if failing and age_s is not None and age_s > red_threshold:
            red_stalled.append(
                {
                    "friction_class": "RED_PR_STALLED",
                    "pr": num,
                    "pr_number": num,
                    "head_sha": head_sha,
                    "branch": branch,
                    "failing_checks": list(failing),
                    "age_seconds": round(age_s, 2),
                    "threshold_seconds": red_threshold,
                }
            )

        is_merge_ready = merge_state in ("CLEAN", "HAS_HOOKS") or (
            mergeable == "MERGEABLE" and merge_state != "DIRTY"
        )
        if (
            is_merge_ready
            and len(passing) >= 1
            and len(failing) == 0
            and len(pending) == 0
            and age_s is not None
            and age_s > green_threshold
        ):
            item: dict[str, Any] = {
                "friction_class": "GREEN_PR_STARVED",
                "signal": "MERGE_STARVATION",
                "pr": num,
                "pr_number": num,
                "head_sha": head_sha,
                "branch": branch,
                "passing_checks": list(passing),
                "age_seconds": round(age_s, 2),
                "threshold_seconds": green_threshold,
            }
            if ops_dir is not None:
                from fractalpus import train_state

                blocker = train_state.detect_merge_starvation_blocker(
                    ops_dir, now=current_now
                )
                item["blocker"] = blocker
            green_starved.append(item)

    return {
        "red_pr_stalled": red_stalled,
        "green_pr_starved": green_starved,
        "counts": {
            "red_pr_stalled": len(red_stalled),
            "green_pr_starved": len(green_starved),
        },
    }


class HeartbeatStallMonitor:
    """Detects active non-DONE child shifts with zero mtime progress."""

    def __init__(
        self,
        *,
        stall_seconds: float = 90.0,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.stall_seconds = stall_seconds
        self.now_fn: Callable[[], float] = now_fn or time.time

    @staticmethod
    def _latest_mtime(child: dict[str, Any]) -> float | None:
        mtimes: list[float] = []
        if child.get("last_activity_ts") is not None:
            mtimes.append(float(child["last_activity_ts"]))

        for key in ("shift_card_path", "worktree_path", "transcript_path"):
            raw = child.get(key)
            if not raw:
                continue
            path = Path(str(raw))
            if path.exists():
                mtimes.append(path.stat().st_mtime)
        return max(mtimes) if mtimes else None

    def check_stalls(self, children: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = self.now_fn()
        alerts: list[dict[str, Any]] = []
        for child in children:
            status = str(child.get("status") or child.get("state") or "ACTIVE").upper()
            if status in DONE_STATES:
                continue
            descendants = child.get("active_descendants")
            if isinstance(descendants, int) and descendants > 0:
                continue
            if isinstance(descendants, (list, tuple, set)) and len(descendants) > 0:
                continue

            latest = self._latest_mtime(child)
            if latest is None:
                continue
            idle = now - latest
            if idle > self.stall_seconds:
                alert: dict[str, Any] = {
                    "type": "STALL_HEARTBEAT",
                    "friction_class": "STALLED_LANE_OR_SNIPER",
                    "child": str(child.get("name") or child.get("shift_id") or "unknown"),
                    "status": status,
                    "idle_seconds": round(idle, 2),
                    "stall_seconds": self.stall_seconds,
                    "last_activity_ts": latest,
                }
                for opt_key in ("parent_conversation_id", "level", "role", "slot"):
                    val = child.get(opt_key)
                    if val is not None and (not isinstance(val, str) or val.strip()):
                        alert[opt_key] = val
                alerts.append(alert)
        return alerts


def _run_self_test() -> int:
    merged_cmds: list[list[str]] = []

    def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
        if cmd[:3] == ["gh", "pr", "list"]:
            prs = [
                {
                    "number": 102,
                    "headRefOid": "102deadbeef",
                    "headRefName": "feat/b",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                    "files": [{"path": "b.py"}],
                    "body": "borax: PASS sha=102deadbeef",
                },
                {
                    "number": 101,
                    "headRefOid": "101deadbeef",
                    "headRefName": "feat/a",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                    "files": [{"path": "a.py"}],
                    "body": "borax: PASS sha=101deadbeef",
                },
            ]
            return CommandResult(0, json.dumps(prs), "")
        if cmd[:3] == ["gh", "pr", "merge"]:
            merged_cmds.append(cmd)
            return CommandResult(0, "merged", "")
        if cmd[:3] == ["gh", "pr", "view"]:
            pr_obj = {
                "number": 201,
                "headRefOid": "201deadbeef",
                "headRefName": "feat/fail",
                "statusCheckRollup": [
                    {
                        "name": "pytest",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://example.invalid/org/repo/actions/runs/998877/job/1",
                    }
                ],
            }
            return CommandResult(0, json.dumps(pr_obj), "")
        if cmd[:3] == ["gh", "run", "view"]:
            return CommandResult(
                0,
                "FAILED tests/test_mod.py::test_x - AssertionError: boom\n",
                "",
            )
        return CommandResult(1, "", f"unexpected cmd: {cmd}")

    engine = AutopilotEngine(
        expected_shas={101: "101deadbeef", 102: "WRONG_SHA"},
        required_receipts=["borax"],
        dry_run=False,
        gh_runner=mock_gh,
    )
    events = engine.run(once=True)
    assert len(events) == 2
    assert events[0]["event"] == "PR_BLOCKED" and events[0]["pr"] == 102
    assert events[1]["event"] == "PR_MERGED" and events[1]["pr"] == 101
    assert len(merged_cmds) == 1

    with tempfile.TemporaryDirectory() as tmp:
        diag = diagnose_failed_pr(201, output_dir=tmp, gh_runner=mock_gh)
        assert diag["failed_nodeids"] == ["tests/test_mod.py::test_x"]
        assert diag["affected_files"] == ["tests/test_mod.py"]
        assert (Path(tmp) / "diagnosis.json").exists()
        assert (Path(tmp) / "sniper_brief.md").exists()

    git_calls: list[list[str]] = []

    def mock_git(cmd: list[str], _cwd: str | None) -> CommandResult:
        git_calls.append(cmd)
        if cmd[:3] == ["git", "merge", "--no-ff"] and cmd[-1] == "feat/conflict":
            return CommandResult(1, "", "CONFLICT")
        return CommandResult(0, "deadbeef\n", "")

    stack_fail = build_speculative_stack("origin/main", ["feat/ok", "feat/conflict"], runner=mock_git)
    assert stack_fail["ok"] is False
    assert stack_fail["failed_branch"] == "feat/conflict"
    assert any(c[:3] == ["git", "merge", "--abort"] for c in git_calls)
    assert any(c[:3] == ["git", "worktree", "remove"] for c in git_calls)

    mon = HeartbeatStallMonitor(stall_seconds=90.0, now_fn=lambda: 1000.0)
    alerts = mon.check_stalls(
        [
            {"name": "child-stalled", "status": "ACTIVE", "last_activity_ts": 850.0},
            {"name": "child-done", "status": "DONE", "last_activity_ts": 100.0},
            {"name": "child-active-sub", "status": "ACTIVE", "last_activity_ts": 100.0, "active_descendants": 1},
        ]
    )
    assert len(alerts) == 1
    assert alerts[0]["type"] == "STALL_HEARTBEAT"
    assert alerts[0]["child"] == "child-stalled"

    # Exercise Phase-4 fail-closed rejection on AutopilotEngine
    p4_engine = AutopilotEngine(
        expected_shas={101: "101deadbeef"},
        required_receipts=["borax"],
        dry_run=False,
        ast_merge_driver="auto",
        phase4_gate_runner=lambda _root, _files: {
            "passed": False,
            "verdict": "REJECT_ROUTE_TO_REPAIR",
            "repair_packet": {"verdict": "REJECT_ROUTE_TO_REPAIR", "violation_count": 1},
        },
        gh_runner=mock_gh,
    )
    p4_events = p4_engine.run(once=True)
    assert any(e["event"] == "PR_PHASE4_SEMANTIC_GATE_FAILED" for e in p4_events)
    assert any(e["event"] == "PR_ROUTED_TO_REPAIR" for e in p4_events)

    print(json.dumps({"self_test": "PASS"}))
    return 0


def _release_result_from_ctrl(ctrl: Any, *, ok: bool, error: str | None = None) -> Any:
    from fractalpus.release_train import ReleaseTrainResult

    return ReleaseTrainResult(
        ok=ok,
        state=ctrl.state.value,
        version=ctrl.config.version,
        tag=ctrl.tag,
        release_branch=ctrl.release_branch,
        commit_sha=ctrl.commit_sha,
        artifacts=ctrl.artifacts,
        sha256sums_path=ctrl.sha256sums_path,
        provenance_path=ctrl.provenance_path,
        rollback_receipt_path=ctrl.rollback_receipt_path,
        canary_receipt=ctrl.canary_receipt,
        timings_ms=ctrl.timings_ms,
        events=ctrl.events,
        error=error,
    )


def release_cut(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dry_run: bool = True,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Cut a release branch for the given version."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dry_run=dry_run,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    try:
        ctrl.cut_branch()
        return _release_result_from_ctrl(ctrl, ok=True)
    except Exception as exc:  # noqa: BLE001
        return _release_result_from_ctrl(ctrl, ok=False, error=str(exc))
    finally:
        ctrl._cleanup_worktree()


def release_verify(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dist_dir: str | Path | None = None,
    dry_run: bool = True,
    draft_notes: bool = False,
    skip_canary: bool = False,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Build, attest, and run cold-canary verification for a release."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dist_dir=Path(dist_dir) if dist_dir is not None else None,
        dry_run=dry_run,
        draft_notes=draft_notes,
        skip_canary=skip_canary,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    try:
        ctrl.build_and_attest()
        ctrl.run_cold_canary()
        return _release_result_from_ctrl(ctrl, ok=True)
    except Exception as exc:  # noqa: BLE001
        return _release_result_from_ctrl(ctrl, ok=False, error=str(exc))
    finally:
        ctrl._cleanup_worktree()


def release_publish(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dist_dir: str | Path | None = None,
    dry_run: bool = True,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Publish the release tag and GitHub release."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dist_dir=Path(dist_dir) if dist_dir is not None else None,
        dry_run=dry_run,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    try:
        ctrl.publish_tag()
        return _release_result_from_ctrl(ctrl, ok=True)
    except Exception as exc:  # noqa: BLE001
        return _release_result_from_ctrl(ctrl, ok=False, error=str(exc))
    finally:
        ctrl._cleanup_worktree()


def release_run(
    version: str,
    *,
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    dist_dir: str | Path | None = None,
    dry_run: bool = True,
    draft_notes: bool = False,
    skip_canary: bool = False,
    json_output: bool = False,
    runner: CommandRunner | None = None,
    gh_runner: CommandRunner | None = None,
) -> Any:
    """Run the full release train FSM."""
    from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController

    config = ReleaseTrainConfig(
        version=version,
        base_ref=base_ref,
        repo_root=Path(repo_root),
        dist_dir=Path(dist_dir) if dist_dir is not None else None,
        dry_run=dry_run,
        draft_notes=draft_notes,
        skip_canary=skip_canary,
        json_output=json_output,
    )
    ctrl = ReleaseTrainController(config, runner=runner, gh_runner=gh_runner)
    return ctrl.run()


def build_drain_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot drain",
        description="One-pass deterministic GitHub PR merge queue drain.",
    )
    parser.add_argument(
        "--prs",
        nargs="+",
        required=True,
        help="PR numbers (space- or comma-separated).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub repository (owner/name).",
    )
    parser.add_argument(
        "--auto-merge",
        action="store_true",
        help="Enable GitHub auto-merge (--auto --squash) for IN_PROGRESS PRs.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate PRs without executing gh pr merge.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout (always emitted for machine readability).",
    )
    return parser


def run_drain_cli(argv: list[str] | None = None) -> int:
    """Frozen cross-L3 CLI entrypoint for deterministic merge queue draining."""
    parser = build_drain_parser()
    args = parser.parse_args(argv)
    prs = parse_pr_list(args.prs)
    try:
        receipt = drain_prs(
            prs=prs,
            repo=args.repo,
            auto_merge=args.auto_merge,
            dry_run=args.dry_run,
        )
    except RateLimitExceededError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "exit_code": GH_RATE_LIMIT_EXIT_CODE,
                    "attempts": exc.attempts,
                },
                indent=2,
            ),
            flush=True,
        )
        return GH_RATE_LIMIT_EXIT_CODE
    print(json.dumps(receipt, indent=2), flush=True)
    if args.dry_run:
        return 0
    counts = receipt["counts"]
    return 0 if (counts["FAILED"] == 0 and counts["BLOCKED"] == 0) else 1


def build_stream_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot stream",
        description="Streaming PR autopilot with TrainGraph and CAS auto-rebase.",
    )
    parser.add_argument("--repo", default=None)
    parser.add_argument("--pr", type=int, action="append", dest="prs")
    parser.add_argument("--prs", nargs="+", default=None, dest="prs_raw")
    parser.add_argument("--branch-prefix", default=None)
    parser.add_argument("--require-receipt", action="append", dest="receipts")
    parser.add_argument("--interval", type=float, default=0.0)
    parser.add_argument("--max-cycles", type=int, default=1)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-batch-size", type=int, default=DEFAULT_MAX_BATCH_SIZE)
    parser.add_argument("--max-bisect-depth", type=int, default=DEFAULT_MAX_BISECT_DEPTH)
    parser.add_argument("--max-rebase-attempts", type=int, default=DEFAULT_MAX_REBASE_ATTEMPTS)
    parser.add_argument("--auto-rebase", action="store_true")
    parser.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
        help="Semistructured AST merge driver with fail-closed Phase-4 semantic gate.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Opt-in to live merging (defaults to dry-run).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON result payload to stdout.",
    )
    return parser


def run_stream_cli(argv: list[str] | None = None) -> int:
    """Frozen cross-L3 CLI entrypoint for streaming PR autopilot (dry-run by default)."""
    parser = build_stream_parser()
    args = parser.parse_args(argv)
    pr_nums: list[int] = []
    if args.prs:
        pr_nums.extend(int(p) for p in args.prs)
    if args.prs_raw:
        for p in parse_pr_list(args.prs_raw):
            if p not in pr_nums:
                pr_nums.append(p)

    engine = AutopilotEngine(
        repo=args.repo,
        pr_numbers=pr_nums or None,
        branch_prefix=args.branch_prefix,
        required_receipts=args.receipts,
        dry_run=not args.execute,
        interval=args.interval,
        max_cycles=args.max_cycles,
        max_batch_size=args.max_batch_size,
        max_bisect_depth=args.max_bisect_depth,
        max_rebase_attempts=args.max_rebase_attempts,
        auto_rebase=args.auto_rebase,
        ast_merge_driver=args.ast_merge_driver,
    )
    try:
        events = engine.run(once=args.once or (args.max_cycles == 1))
    except RateLimitExceededError as exc:
        err_payload = {
            "error": str(exc),
            "exit_code": GH_RATE_LIMIT_EXIT_CODE,
            "attempts": exc.attempts,
        }
        print(json.dumps(err_payload, indent=2), flush=True)
        return GH_RATE_LIMIT_EXIT_CODE

    payload = {
        "dry_run": not args.execute,
        "execute": bool(args.execute),
        "events": events,
    }
    if args.json:
        print(json.dumps(payload, indent=2), flush=True)
    else:
        print(json.dumps(events, indent=2), flush=True)
    if not args.execute:
        return 0
    has_failure = any(e.get("event") in {"PR_MERGE_FAILED", "PR_REBASE_FAILED"} for e in events)
    return 1 if has_failure else 0


def _load_org_vitals(repo_root: str | Path | None = None) -> Any | None:
    existing = sys.modules.get("org_vitals") or sys.modules.get("scripts.org_vitals")
    if existing is not None:
        return existing

    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root).resolve() / "scripts" / "org_vitals.py")
    candidates.append(Path(__file__).resolve().parent.parent / "scripts" / "org_vitals.py")

    script_path = next((p for p in candidates if p.is_file()), None)
    if script_path is None:
        return None

    spec = importlib.util.spec_from_file_location("org_vitals", script_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules["org_vitals"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001
        sys.modules.pop("org_vitals", None)
        return None
    return module


def _load_prs_json(prs_json_path: str | Path) -> list[dict[str, Any]]:
    raw = json.loads(Path(prs_json_path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("prs"), list):
        return raw["prs"]
    raise ValueError(f"Expected JSON list or {{'prs': [...]}} in {prs_json_path}")


_NON_FRICTION_COUNT_KEYS: frozenset[str] = frozenset({
    "emitted_alerts",
    "suppressed_alerts",
    "total",
    "alerts_emitted",
})


def _count_friction_alerts(result: dict[str, Any]) -> int:
    alerts = result.get("alerts")
    if isinstance(alerts, list):
        return len(alerts)
    alarms = result.get("alarms")
    if isinstance(alarms, list):
        return len(alarms)
    counts = result.get("counts")
    if isinstance(counts, dict):
        return sum(
            int(v)
            for k, v in counts.items()
            if k not in _NON_FRICTION_COUNT_KEYS
            and isinstance(v, (int, float))
            and not isinstance(v, bool)
        )
    return len(result.get("red_pr_stalled") or []) + len(
        result.get("green_pr_starved") or []
    )


def build_friction_radar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot friction-radar",
        description="Evaluate open PRs and ops state for friction radar alerts.",
    )
    parser.add_argument("--repo", default=None)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--ops-dir", default=None)
    parser.add_argument("--prs-json", default=None)
    parser.add_argument("--red-pr-threshold", type=float, default=120.0)
    parser.add_argument("--green-pr-threshold", type=float, default=300.0)
    parser.add_argument("--emit-alerts", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fail-on-friction", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def run_friction_radar_cli(argv: list[str] | None = None) -> int:
    """CLI entrypoint for PR and org friction radar evaluation."""
    parser = build_friction_radar_parser()
    args = parser.parse_args(argv)
    ops_dir = (
        Path(args.ops_dir)
        if args.ops_dir
        else (Path(args.repo_root).resolve() / ".ops")
    )
    loaded_prs = _load_prs_json(args.prs_json) if args.prs_json else None

    ov = _load_org_vitals(args.repo_root)
    run_fn = getattr(ov, "run_friction_radar", None) if ov is not None else None
    try:
        if callable(run_fn):
            sig = inspect.signature(run_fn)
            candidate_kwargs: dict[str, Any] = {
                "repo": args.repo,
                "repo_root": args.repo_root,
                "ops_dir": ops_dir,
                "emit_alerts": bool(args.emit_alerts and not args.dry_run),
                "dry_run": args.dry_run,
                "fetch_live_prs": (loaded_prs is None),
                "red_pr_threshold_s": args.red_pr_threshold,
                "green_pr_threshold_s": args.green_pr_threshold,
            }
            if loaded_prs is not None:
                candidate_kwargs["prs"] = loaded_prs
            params = sig.parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            call_kwargs = {
                k: v
                for k, v in candidate_kwargs.items()
                if accepts_var_kw or k in params
            }
            result = run_fn(**call_kwargs)
        else:
            prs = (
                loaded_prs
                if loaded_prs is not None
                else AutopilotEngine(
                    repo=args.repo, friction_radar=True
                ).fetch_candidate_prs()
            )
            result = evaluate_pr_friction_signals(
                prs,
                red_pr_threshold_s=args.red_pr_threshold,
                green_pr_threshold_s=args.green_pr_threshold,
                ops_dir=ops_dir,
            )
            if args.emit_alerts and not args.dry_run:
                from fractalpus import train_state

                emitted: list[dict[str, Any]] = []
                for item in (*result["red_pr_stalled"], *result["green_pr_starved"]):
                    dedup_key = (
                        f"{item['friction_class']}:{item['pr_number']}"
                        f":{item.get('head_sha', '')}"
                    )
                    emitted.append(
                        train_state.append_friction_alert(
                            ops_dir,
                            item,
                            dedup_key=dedup_key,
                        )
                    )
                result["emitted_alerts"] = emitted
    except RateLimitExceededError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "exit_code": GH_RATE_LIMIT_EXIT_CODE,
                    "attempts": exc.attempts,
                },
                indent=2,
            ),
            flush=True,
        )
        return GH_RATE_LIMIT_EXIT_CODE

    total = _count_friction_alerts(result)
    if args.json:
        print(json.dumps(result, indent=2), flush=True)
    else:
        if isinstance(result.get("alerts"), list):
            print(f"friction-radar: {total} alert(s)")
            for alert in result["alerts"]:
                if isinstance(alert, dict):
                    fc = alert.get("friction_class") or alert.get("type") or "ALERT"
                    pr_num = alert.get("pr_number")
                    if pr_num is None:
                        pr_num = alert.get("pr")
                    suffix = f" PR #{pr_num}" if pr_num is not None else ""
                    print(f"- {fc}{suffix}")
        else:
            red_items = result.get("red_pr_stalled") or []
            green_items = result.get("green_pr_starved") or []
            red_prs = [
                f"#{i.get('pr_number', i.get('pr'))}"
                for i in red_items
                if isinstance(i, dict)
            ]
            green_prs = [
                f"#{i.get('pr_number', i.get('pr'))}"
                for i in green_items
                if isinstance(i, dict)
            ]
            print(
                f"friction-radar: {total} alert(s) "
                f"(red_pr_stalled={len(red_items)}"
                f"{' [' + ', '.join(red_prs) + ']' if red_prs else ''}, "
                f"green_pr_starved={len(green_items)}"
                f"{' [' + ', '.join(green_prs) + ']' if green_prs else ''})"
            )

    if args.dry_run:
        return 0
    if args.fail_on_friction and total > 0:
        return 1
    return 0


def build_convergence_proof_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.train_autopilot convergence-proof",
        description="Run the 6-stage autonomous release-train convergence proof verifier.",
    )
    parser.add_argument("--spec", default=None, help="Path to convergence proof spec JSON file.")
    parser.add_argument("--spec-json", default=None, help="Inline JSON string for convergence proof spec.")
    parser.add_argument("--output", default=None, help="Optional path to write the sealed JSON proof bundle.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    return parser


def run_convergence_proof_cli(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the autonomous release-train convergence proof verifier."""
    from fractalpus.release_train.autonomous_convergence_proof import (
        EXIT_AIRLOCK_VIOLATION,
        EXIT_FAIL,
        EXIT_PASS,
        verify_autonomous_convergence,
    )

    parser = build_convergence_proof_parser()
    args = parser.parse_args(argv)
    if args.spec_json is not None:
        spec = json.loads(args.spec_json)
    elif args.spec is not None:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    else:
        parser.error("one of --spec or --spec-json is required")
        return EXIT_FAIL

    report = verify_autonomous_convergence(spec)
    bundle = report.to_dict()
    rendered = json.dumps(bundle, indent=2 if args.pretty else None)
    if args.output is not None:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered, flush=True)
    if report.airlock_violated:
        return EXIT_AIRLOCK_VIOLATION
    return EXIT_PASS if report.passed else EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus.train_autopilot")
    parser.add_argument("--self-test", action="store_true", help="Run offline self-tests")
    sub = parser.add_subparsers(dest="command")

    p_auto = sub.add_parser("autopilot", help="Run PR autopilot state machine")
    p_auto.add_argument("--repo", default=None)
    p_auto.add_argument("--pr", type=int, action="append", dest="prs")
    p_auto.add_argument("--branch-prefix", default=None)
    p_auto.add_argument("--interval", type=float, default=15.0)
    p_auto.add_argument("--max-cycles", type=int, default=None)
    p_auto.add_argument("--once", action="store_true")
    p_auto.add_argument("--execute", action="store_true")
    p_auto.add_argument("--require-receipt", action="append", dest="receipts")
    p_auto.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
    )

    p_diag = sub.add_parser("diagnose-pr", help="Diagnose failed CI checks on a PR")
    p_diag.add_argument("--pr", type=int, required=True)
    p_diag.add_argument("--repo", default=None)
    p_diag.add_argument("--output-dir", default=None)

    p_stack = sub.add_parser("speculative-stack", help="Build speculative integration ref")
    p_stack.add_argument("--base-ref", required=True)
    p_stack.add_argument("--branch", action="append", required=True, dest="branches")
    p_stack.add_argument("--target-ref", default="refs/heads/speculative/next")
    p_stack.add_argument("--repo-dir", default=".")
    p_stack.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
    )

    p_drain = sub.add_parser("drain", help="One-pass deterministic merge queue drain")
    p_drain.add_argument("--prs", nargs="+", required=True)
    p_drain.add_argument("--repo", default=None)
    p_drain.add_argument("--auto-merge", action="store_true")
    p_drain.add_argument("--dry-run", action="store_true")
    p_drain.add_argument("--json", action="store_true")

    p_stream = sub.add_parser("stream", help="Streaming PR autopilot (dry-run default)")
    p_stream.add_argument("--repo", default=None)
    p_stream.add_argument("--pr", type=int, action="append", dest="prs")
    p_stream.add_argument("--prs", nargs="+", default=None, dest="prs_raw")
    p_stream.add_argument("--branch-prefix", default=None)
    p_stream.add_argument("--require-receipt", action="append", dest="receipts")
    p_stream.add_argument("--interval", type=float, default=0.0)
    p_stream.add_argument("--max-cycles", type=int, default=1)
    p_stream.add_argument("--once", action="store_true")
    p_stream.add_argument("--max-batch-size", type=int, default=DEFAULT_MAX_BATCH_SIZE)
    p_stream.add_argument("--max-bisect-depth", type=int, default=DEFAULT_MAX_BISECT_DEPTH)
    p_stream.add_argument("--max-rebase-attempts", type=int, default=DEFAULT_MAX_REBASE_ATTEMPTS)
    p_stream.add_argument("--auto-rebase", action="store_true")
    p_stream.add_argument(
        "--ast-merge-driver",
        choices=AST_MERGE_DRIVERS,
        default="off",
    )
    p_stream.add_argument("--execute", action="store_true")
    p_stream.add_argument("--json", action="store_true")

    p_fr = sub.add_parser(
        "friction-radar",
        help="Evaluate open PRs and ops state for friction radar alerts",
    )
    p_fr.add_argument("--repo", default=None)
    p_fr.add_argument("--repo-root", default=".")
    p_fr.add_argument("--ops-dir", default=None)
    p_fr.add_argument("--prs-json", default=None)
    p_fr.add_argument("--red-pr-threshold", type=float, default=120.0)
    p_fr.add_argument("--green-pr-threshold", type=float, default=300.0)
    p_fr.add_argument("--emit-alerts", action="store_true")
    p_fr.add_argument("--dry-run", action="store_true")
    p_fr.add_argument("--fail-on-friction", action="store_true")
    p_fr.add_argument("--json", action="store_true")

    p_cp = sub.add_parser(
        "convergence-proof",
        help="Run the 6-stage autonomous release-train convergence proof verifier",
    )
    p_cp.add_argument("--spec", default=None)
    p_cp.add_argument("--spec-json", default=None)
    p_cp.add_argument("--output", default=None)
    p_cp.add_argument("--pretty", action="store_true")

    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()

    if args.command == "autopilot":
        engine = AutopilotEngine(
            repo=args.repo,
            pr_numbers=args.prs,
            branch_prefix=args.branch_prefix,
            required_receipts=args.receipts,
            dry_run=not args.execute,
            interval=args.interval,
            max_cycles=args.max_cycles,
            ast_merge_driver=args.ast_merge_driver,
        )
        try:
            events = engine.run(once=args.once)
        except RateLimitExceededError as exc:
            print(json.dumps({"error": str(exc), "exit_code": GH_RATE_LIMIT_EXIT_CODE}, indent=2))
            return GH_RATE_LIMIT_EXIT_CODE
        print(json.dumps(events, indent=2))
        return 0

    if args.command == "diagnose-pr":
        try:
            diag = diagnose_failed_pr(args.pr, repo=args.repo, output_dir=args.output_dir)
        except RateLimitExceededError as exc:
            print(json.dumps({"error": str(exc), "exit_code": GH_RATE_LIMIT_EXIT_CODE}, indent=2))
            return GH_RATE_LIMIT_EXIT_CODE
        print(json.dumps(diag, indent=2))
        return 0

    if args.command == "speculative-stack":
        res = build_speculative_stack(
            args.base_ref,
            args.branches,
            target_ref=args.target_ref,
            repo_dir=args.repo_dir,
            ast_merge_driver=args.ast_merge_driver,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "drain":
        fwd: list[str] = ["--prs", *args.prs]
        if args.repo is not None:
            fwd.extend(["--repo", args.repo])
        if args.auto_merge:
            fwd.append("--auto-merge")
        if args.dry_run:
            fwd.append("--dry-run")
        if args.json:
            fwd.append("--json")
        return run_drain_cli(fwd)

    if args.command == "stream":
        fwd_stream: list[str] = []
        if args.repo is not None:
            fwd_stream.extend(["--repo", args.repo])
        for p in args.prs or []:
            fwd_stream.extend(["--pr", str(p)])
        if args.prs_raw:
            fwd_stream.extend(["--prs", *args.prs_raw])
        if args.branch_prefix is not None:
            fwd_stream.extend(["--branch-prefix", args.branch_prefix])
        for r in args.receipts or []:
            fwd_stream.extend(["--require-receipt", r])
        fwd_stream.extend(["--interval", str(args.interval)])
        fwd_stream.extend(["--max-cycles", str(args.max_cycles)])
        if args.once:
            fwd_stream.append("--once")
        fwd_stream.extend(["--max-batch-size", str(args.max_batch_size)])
        fwd_stream.extend(["--max-bisect-depth", str(args.max_bisect_depth)])
        fwd_stream.extend(["--max-rebase-attempts", str(args.max_rebase_attempts)])
        if args.auto_rebase:
            fwd_stream.append("--auto-rebase")
        fwd_stream.extend(["--ast-merge-driver", args.ast_merge_driver])
        if args.execute:
            fwd_stream.append("--execute")
        if args.json:
            fwd_stream.append("--json")
        return run_stream_cli(fwd_stream)

    if args.command == "friction-radar":
        fwd_fr: list[str] = []
        if args.repo is not None:
            fwd_fr.extend(["--repo", args.repo])
        if args.repo_root is not None:
            fwd_fr.extend(["--repo-root", args.repo_root])
        if args.ops_dir is not None:
            fwd_fr.extend(["--ops-dir", args.ops_dir])
        if args.prs_json is not None:
            fwd_fr.extend(["--prs-json", args.prs_json])
        fwd_fr.extend(["--red-pr-threshold", str(args.red_pr_threshold)])
        fwd_fr.extend(["--green-pr-threshold", str(args.green_pr_threshold)])
        if args.emit_alerts:
            fwd_fr.append("--emit-alerts")
        if args.dry_run:
            fwd_fr.append("--dry-run")
        if args.fail_on_friction:
            fwd_fr.append("--fail-on-friction")
        if args.json:
            fwd_fr.append("--json")
        return run_friction_radar_cli(fwd_fr)

    if args.command == "convergence-proof":
        fwd_cp: list[str] = []
        if args.spec is not None:
            fwd_cp.extend(["--spec", args.spec])
        if args.spec_json is not None:
            fwd_cp.extend(["--spec-json", args.spec_json])
        if args.output is not None:
            fwd_cp.extend(["--output", args.output])
        if args.pretty:
            fwd_cp.append("--pretty")
        return run_convergence_proof_cli(fwd_cp)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
