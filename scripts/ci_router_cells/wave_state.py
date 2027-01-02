"""Wave CI state persistence, subprocess runner, and PR failure routing."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.ci_router_helpers import (
    STRIKE_ESCALATION_THRESHOLD,
    _attempt_fingerprint,
    _check_name,
    _extract_run_id,
    _norm_state,
    classify_checks,
    classify_ci_failure,
    extract_failure_excerpt,
    is_pr_merged,
)

DEFAULT_GH_TIMEOUT_SECONDS = 30

RunnerFn = Callable[[list[str], int], subprocess.CompletedProcess[str]]


def default_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Run a subprocess command with a bounded timeout."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def load_manifest(path: Path) -> dict[str, Any]:
    """Load a wave PR routing manifest from JSON."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Manifest root must be a JSON object")  # noqa: TRY004 - preserve public contract
    return data


def load_state(path: Path | None) -> dict[str, Any]:
    """Load persisted failure-strike state, or return an empty default."""
    if path is None or not path.exists():
        return {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}
    data.setdefault("strikes", {})
    data.setdefault("seen_attempts", {})
    data.setdefault("wave_merged_notified", False)
    return data


@contextmanager
def _state_file_lock(
    path: Path,
    timeout_seconds: float = 5.0,
    stale_seconds: float = 30.0,
    poll_interval: float = 0.02,
) -> Iterator[None]:
    """Acquire a lightweight sibling lock file via O_CREAT | O_EXCL."""
    lock_path = path.with_name(f"{path.name}.lock")
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_seconds:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for state lock: {lock_path}")
            time.sleep(poll_interval)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def save_state(path: Path | None, state: dict[str, Any]) -> None:
    """Persist failure-strike state atomically with a sibling lock file."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    with _state_file_lock(path):
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            last_err: OSError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp_path, path)
                    last_err = None
                    break
                except (PermissionError, OSError) as exc:
                    last_err = exc
                    time.sleep(0.02 * (attempt + 1))
            if last_err is not None:
                raise last_err
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def fetch_pr_status(
    pr_number: int,
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Fetch PR state and statusCheckRollup via ``gh pr view`` with bounded timeout."""
    cmd = ["gh", "pr", "view", str(pr_number), "--json", "number,state,headRefName,headRefOid,statusCheckRollup,url"]
    if repo:
        cmd.extend(["--repo", repo])
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr view failed for PR #{pr_number}: {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout)


def fetch_failing_log(
    run_id: str,
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> str:
    """Fetch failing job logs for a GitHub Actions run ID with bounded timeout."""
    cmd = ["gh", "run", "view", run_id, "--log-failed"]
    if repo:
        cmd.extend(["--repo", repo])
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        return f"(failed to fetch log for run {run_id}: {proc.stderr.strip() or 'non-zero exit'})"
    return proc.stdout


def route_wave_ci(
    manifest: dict[str, Any],
    state: dict[str, Any],
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Evaluate all wave PRs and produce deterministic L1/L0 routing decisions.

    Args:
        manifest: Mapping with ``wave`` (str) and ``prs`` (list of dicts with
            ``number``, ``owner_l1``, and optional ``branch``).
        state: Mutable strike-tracking state dict.
        repo: Optional ``owner/repo`` slug passed to ``gh``.
        timeout: Bounded subprocess timeout in seconds for each ``gh`` call.
        runner: Subprocess runner callable (injectable for unit tests).

    Returns:
        Structured report containing ``pr_results``, ``l1_routes``, and ``l0_wakes``.
    """
    wave = str(manifest.get("wave") or "unknown-wave")
    pr_entries = manifest.get("prs") or []
    strikes: dict[str, int] = state.setdefault("strikes", {})
    seen_attempts: dict[str, bool] = state.setdefault("seen_attempts", {})

    pr_results: list[dict[str, Any]] = []
    l1_routes: list[dict[str, Any]] = []
    l0_wakes: list[dict[str, Any]] = []

    merged_count = 0

    for entry in pr_entries:
        pr_number = int(entry["number"])
        owner_l1 = str(entry["owner_l1"])
        branch = str(entry.get("branch") or "")

        pr_data = fetch_pr_status(pr_number, repo=repo, timeout=timeout, runner=runner)
        if not branch:
            branch = str(pr_data.get("headRefName") or "")

        if is_pr_merged(pr_data):
            merged_count += 1
            pr_results.append(
                {
                    "pr": pr_number,
                    "branch": branch,
                    "owner_l1": owner_l1,
                    "status": "merged",
                    "logs_fetched": 0,
                }
            )
            continue

        buckets = classify_checks(pr_data.get("statusCheckRollup"))
        failing = buckets["failing"]
        pending = buckets["pending"]
        passing = buckets["passing"]

        if not failing:
            # Never fetch logs on passing or pending PRs.
            if pending:
                status = "pending"
            elif passing:
                status = "passing"
            else:
                status = "pending"
            pr_results.append(
                {
                    "pr": pr_number,
                    "branch": branch,
                    "owner_l1": owner_l1,
                    "status": status,
                    "passing_count": len(passing),
                    "pending_count": len(pending),
                    "logs_fetched": 0,
                }
            )
            continue

        head_sha = str(pr_data.get("headRefOid") or "")
        logs_fetched = 0
        for check in failing:
            check_name = _check_name(check)
            run_id = _extract_run_id(check)
            attempt_fingerprint = _attempt_fingerprint(check)
            attempt_key = f"pr:{pr_number}:sha:{head_sha}:check:{check_name}:attempt:{attempt_fingerprint}"
            strike_key = f"pr:{pr_number}:{check_name}"
            is_new_attempt = attempt_key not in seen_attempts
            if is_new_attempt:
                seen_attempts[attempt_key] = True
                strikes[strike_key] = int(strikes.get(strike_key, 0)) + 1
            strike_count = int(strikes.get(strike_key, 0))

            if run_id:
                raw_log = fetch_failing_log(run_id, repo=repo, timeout=timeout, runner=runner)
                logs_fetched += 1
            else:
                raw_log = str(check.get("output") or check.get("description") or "")

            excerpt = extract_failure_excerpt(raw_log)
            triage = classify_ci_failure(
                raw_log,
                check_name=check_name,
                conclusion=_norm_state(check.get("conclusion")),
            )
            route_payload = {
                "target": owner_l1,
                "wave": wave,
                "pr": pr_number,
                "branch": branch,
                "check": check_name,
                "run_id": run_id,
                "head_sha": head_sha,
                "attempt_fingerprint": attempt_fingerprint,
                "strike_count": strike_count,
                "excerpt": excerpt,
                "triage": triage,
            }
            l1_routes.append(route_payload)

            if is_new_attempt and strike_count >= STRIKE_ESCALATION_THRESHOLD:
                l0_wakes.append(
                    {
                        "reason": "two_strike_escalation",
                        "wave": wave,
                        "pr": pr_number,
                        "branch": branch,
                        "owner_l1": owner_l1,
                        "check": check_name,
                        "head_sha": head_sha,
                        "attempt_fingerprint": attempt_fingerprint,
                        "strike_count": strike_count,
                        "excerpt": excerpt,
                        "triage": triage,
                    }
                )

        pr_results.append(
            {
                "pr": pr_number,
                "branch": branch,
                "owner_l1": owner_l1,
                "status": "failing",
                "failing_count": len(failing),
                "logs_fetched": logs_fetched,
            }
        )

    all_merged = len(pr_entries) > 0 and merged_count == len(pr_entries)
    if all_merged and not state.get("wave_merged_notified"):
        state["wave_merged_notified"] = True
        l0_wakes.append(
            {
                "reason": "wave_merged",
                "wave": wave,
                "merged_count": merged_count,
                "total_prs": len(pr_entries),
            }
        )

    return {
        "wave": wave,
        "all_merged": all_merged,
        "pr_results": pr_results,
        "l1_routes": l1_routes,
        "l0_wakes": l0_wakes,
    }
