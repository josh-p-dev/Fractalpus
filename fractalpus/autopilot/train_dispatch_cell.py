"""Wave/PR dispatch selection, TrainGraph, CAS branch updates, drain, and speculative stacking cell."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.autopilot.os_backpressure_wave_governor import (
    _utc_now_iso,
)
from fractalpus.autopilot.phase4_semantic_gate import (
    normalize_ast_merge_driver,
    run_phase4_semantic_gate,
    run_semistructured_ast_merge,
)
from fractalpus.autopilot.train_recovery_cell import (
    DEFAULT_GH_TIMEOUT,
    CommandResult,
    CommandRunner,
    _default_drain_runner,
    _default_runner,
    _invoke_drain_runner_with_backoff,
    _invoke_gh_cmd_with_backoff,
    evaluate_pr_friction_signals,
)

SUCCESS_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})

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

DEFAULT_MAX_BATCH_SIZE = 64
DEFAULT_MAX_BISECT_DEPTH = 8
DEFAULT_MAX_REBASE_ATTEMPTS = 6

ZERO_SHA = "0000000000000000000000000000000000000000"

_DEPENDS_ON_LINE_RE = re.compile(r"(?im)\bDepends-on\s*:\s*([^\n]+)")
_PR_REF_RE = re.compile(r"#(\d+)\b")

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

