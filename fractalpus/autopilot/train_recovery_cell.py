"""Rate-limit/backoff retry primitives, CI failure diagnosis, and stall/friction detection for train autopilot."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FAILURE_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED"})
DONE_STATES = frozenset({"DONE", "COMPLETED", "KILLED", "CLOSED", "MERGED"})

DEFAULT_SUBPROCESS_TIMEOUT = 60.0
DEFAULT_GH_TIMEOUT = 30.0

GH_RATE_LIMIT_EXIT_CODE = 75
RATE_LIMIT_BACKOFF_SCHEDULE: tuple[float, ...] = (2.0, 4.0, 8.0)
RATE_LIMIT_MAX_RETRIES = 3
RATE_LIMIT_MAX_BACKOFF_SECONDS = 60.0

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


def _check_rollup_entry(entry: dict[str, Any]) -> str:
    """Classify one statusCheckRollup entry into failing, pending, or passing."""
    state = str(entry.get("state") or "").upper()
    status = str(entry.get("status") or "").upper()
    conclusion = str(entry.get("conclusion") or "").upper()

    if conclusion in _FAILING_STATES or state in _FAILING_STATES:
        return "failing"
    if (
        status in _PENDING_STATES
        or state in _PENDING_STATES
        or (status and status != "COMPLETED")
    ):
        return "pending"
    if conclusion in _PASSING_STATES or state in _PASSING_STATES:
        return "passing"
    if status == "COMPLETED" and not conclusion:
        return "pending"
    return "pending"


def _classify_rollup(
    rollup: Sequence[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition statusCheckRollup entries into (failing, pending, passing)."""
    failing: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    passing: list[dict[str, Any]] = []
    for entry in rollup or ():
        if not isinstance(entry, dict):
            continue
        bucket = _check_rollup_entry(entry)
        if bucket == "failing":
            failing.append(entry)
        elif bucket == "passing":
            passing.append(entry)
        else:
            pending.append(entry)
    return failing, pending, passing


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


def _load_org_vitals(repo_root: str | Path | None = None) -> Any | None:
    existing = sys.modules.get("org_vitals") or sys.modules.get("scripts.org_vitals")
    if existing is not None:
        return existing

    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root).resolve() / "scripts" / "org_vitals.py")
    candidates.append(Path(__file__).resolve().parent.parent.parent / "scripts" / "org_vitals.py")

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
