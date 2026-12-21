"""Zero-token PR autopilot, CI failure diagnosis, speculative stacking, and stall monitor."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable


SUCCESS_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
FAILURE_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED"})
DONE_STATES = frozenset({"DONE", "COMPLETED", "KILLED", "CLOSED", "MERGED"})


@dataclass(frozen=True)
class CommandResult:
    """Result of running an external command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[[list[str], str | None], CommandResult]


DEFAULT_SUBPROCESS_TIMEOUT = 60.0
ZERO_SHA = "0000000000000000000000000000000000000000"


def _default_runner(
    cmd: list[str],
    cwd: str | None = None,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT,
) -> CommandResult:
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_head_sha(sha: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", sha or ""))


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

    # Check-runs in statusCheckRollup are bound to headRefOid by GitHub.
    for entry in pr_data.get("statusCheckRollup") or []:
        name = str(entry.get("name") or entry.get("context") or "").strip()
        if name == receipt or name == f"receipt:{receipt}":
            ok, _ = _check_rollup_entry(entry)
            if ok:
                return True

    # Body receipts must be explicitly SHA-pinned to headRefOid.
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
    """Zero-token PR state machine with stale-CI guard and overlap detection."""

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
        interval: float = 15.0,
        max_cycles: int | None = None,
        runner: CommandRunner | None = None,
        gh_runner: CommandRunner | None = None,
        sleep_fn: Callable[[float], None] | None = None,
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
        self.runner: CommandRunner = gh_runner or runner or _default_runner
        self.sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self.event_sink = event_sink

    def _emit(self, event: dict[str, Any]) -> dict[str, Any]:
        payload = {"ts": _utc_now_iso(), **event}
        if self.event_sink is not None:
            self.event_sink(payload)
        return payload

    def _gh(self, args: list[str]) -> CommandResult:
        cmd = ["gh", *args]
        if self.repo and "--repo" not in args:
            cmd.extend(["--repo", self.repo])
        return self.runner(cmd, None)

    def fetch_candidate_prs(self) -> list[dict[str, Any]]:
        fields = "number,headRefOid,headRefName,mergeable,statusCheckRollup,files,body,state"
        if self.pr_numbers:
            prs: list[dict[str, Any]] = []
            for num in self.pr_numbers:
                res = self._gh(["pr", "view", str(num), "--json", fields])
                if res.returncode != 0:
                    raise RuntimeError(f"gh pr view {num} failed: {res.stderr.strip()}")
                prs.append(json.loads(res.stdout))
            return prs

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
        files_by_pr: dict[int, set[str]] = {
            int(pr["number"]): _parse_pr_files(pr) for pr in prs
        }
        overlaps: dict[int, list[int]] = {num: [] for num in files_by_pr}
        nums = sorted(files_by_pr)
        for i, num_a in enumerate(nums):
            for num_b in nums[i + 1 :]:
                if files_by_pr[num_a] & files_by_pr[num_b]:
                    overlaps[num_a].append(num_b)
                    overlaps[num_b].append(num_a)
        return overlaps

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
        reasons: list[str] = []

        if not _is_valid_head_sha(head_sha):
            reasons.append("missing_head_sha" if not head_sha else f"invalid_head_sha:{head_sha}")

        if expected_sha and head_sha != expected_sha:
            reasons.append(f"stale_sha:expected={expected_sha},actual={head_sha}")

        if mergeable != "MERGEABLE":
            reasons.append(f"not_mergeable:{mergeable}")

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
        overlaps = self.compute_overlap_matrix(prs)
        events: list[dict[str, Any]] = []

        for pr in prs:
            num = int(pr["number"])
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
                # Stop after 1 merge per cycle so the next cycle re-fetches fresh PR state & checks.
                break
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
            self.sleep_fn(self.interval)
        return all_events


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

        if any(
            tok in stripped
            for tok in ("AssertionError", "Exception:", "Error:", "Traceback (most recent call last)")
        ):
            if stripped not in error_lines:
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

    view_res = exec_runner(view_cmd, None)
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
        log_res = exec_runner(log_cmd, None)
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
        (out_path / "diagnosis.json").write_text(
            json.dumps(diagnosis, indent=2) + "\n",
            encoding="utf-8",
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
        (out_path / "sniper_brief.md").write_text("\n".join(brief_lines), encoding="utf-8")

    return diagnosis


def _validate_git_ref(ref: str) -> str:
    if not ref or not isinstance(ref, str):
        raise ValueError("Git ref must be a non-empty string")
    if ref.startswith("-"):
        raise ValueError(f"Git ref must not start with '-': {ref!r}")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in ref):
        raise ValueError(f"Git ref contains invalid control or whitespace characters: {ref!r}")
    if ".." in ref or "@{" in ref or "//" in ref or ref.endswith(".") or ref.endswith("/"):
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
    }

    try:
        add_res = exec_runner(
            ["git", "worktree", "add", "--detach", tmp_dir, base_ref],
            repo_str,
        )
        if add_res.returncode != 0:
            result["error"] = add_res.stderr.strip() or add_res.stdout.strip()
            return result

        for branch in branches:
            merge_res = exec_runner(
                ["git", "merge", "--no-ff", "--no-edit", branch],
                tmp_dir,
            )
            if merge_res.returncode != 0:
                exec_runner(["git", "merge", "--abort"], tmp_dir)
                result["failed_branch"] = branch
                result["error"] = merge_res.stderr.strip() or merge_res.stdout.strip()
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
                alerts.append(
                    {
                        "type": "STALL_HEARTBEAT",
                        "child": str(child.get("name") or child.get("shift_id") or "unknown"),
                        "status": status,
                        "idle_seconds": round(idle, 2),
                        "stall_seconds": self.stall_seconds,
                        "last_activity_ts": latest,
                    }
                )
        return alerts


def _run_self_test() -> int:
    # 1. AutopilotEngine: stale SHA, overlap, and dry-run/execute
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

    # 2. diagnose_failed_pr
    with tempfile.TemporaryDirectory() as tmp:
        diag = diagnose_failed_pr(201, output_dir=tmp, gh_runner=mock_gh)
        assert diag["failed_nodeids"] == ["tests/test_mod.py::test_x"]
        assert diag["affected_files"] == ["tests/test_mod.py"]
        assert (Path(tmp) / "diagnosis.json").exists()
        assert (Path(tmp) / "sniper_brief.md").exists()

    # 3. build_speculative_stack (fail-closed on conflict)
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

    # 4. HeartbeatStallMonitor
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
    except Exception as exc:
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
    except Exception as exc:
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
    except Exception as exc:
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

    p_diag = sub.add_parser("diagnose-pr", help="Diagnose failed CI checks on a PR")
    p_diag.add_argument("--pr", type=int, required=True)
    p_diag.add_argument("--repo", default=None)
    p_diag.add_argument("--output-dir", default=None)

    p_stack = sub.add_parser("speculative-stack", help="Build speculative integration ref")
    p_stack.add_argument("--base-ref", required=True)
    p_stack.add_argument("--branch", action="append", required=True, dest="branches")
    p_stack.add_argument("--target-ref", default="refs/heads/speculative/next")
    p_stack.add_argument("--repo-dir", default=".")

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
        )
        events = engine.run(once=args.once)
        print(json.dumps(events, indent=2))
        return 0

    if args.command == "diagnose-pr":
        diag = diagnose_failed_pr(args.pr, repo=args.repo, output_dir=args.output_dir)
        print(json.dumps(diag, indent=2))
        return 0

    if args.command == "speculative-stack":
        res = build_speculative_stack(
            args.base_ref,
            args.branches,
            target_ref=args.target_ref,
            repo_dir=args.repo_dir,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
