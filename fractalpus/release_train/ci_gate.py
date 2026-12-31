# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""CI status gating via pluggable provider or GitHub CLI (`gh`)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .git_history import get_head_sha, resolve_github_repo
from .regression_bisector import BisectPredicate, BisectWitness, bisect_regression


@dataclass(frozen=True)
class CIStatus:
    """Result of querying CI check status for a commit SHA."""

    green: bool
    state: str
    head_sha: str
    checks_total: int = 0
    checks_failed: int = 0
    detail: str = ""
    source: str = "gh"
    bisect_witness: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


StatusProvider = Callable[[Path, str], CIStatus]

_GREEN_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_TERMINAL_CI_STATES = frozenset({"success", "failure"})
_CI_STATUS_CACHE: dict[tuple[str, str, str], CIStatus] = {}


def clear_ci_status_cache() -> None:
    """Clear the module-level terminal CI status memoization cache."""
    _CI_STATUS_CACHE.clear()


def bisect_ci_regression(
    repo_root: Path,
    *,
    good_ref: str,
    bad_ref: str = "HEAD",
    predicate: BisectPredicate,
    timeout_seconds: float | None = None,
) -> BisectWitness:
    """Run detached-worktree regression bisection for a failing CI revision."""
    return bisect_regression(
        repo_root,
        good_ref=good_ref,
        bad_ref=bad_ref,
        predicate=predicate,
        timeout_seconds=timeout_seconds,
    )


def _maybe_attach_bisect_witness(
    repo_root: Path,
    status: CIStatus,
    *,
    branch: str,
    bisect_good_ref: str,
    bisect_predicate: BisectPredicate | None,
) -> CIStatus:
    """Attach a regression bisect witness when CI fails and a bisect spec is provided."""
    good = bisect_good_ref.strip()
    if status.green or status.state != "failure" or not good or bisect_predicate is None:
        return status
    witness = bisect_ci_regression(
        repo_root,
        good_ref=good,
        bad_ref=status.head_sha or branch,
        predicate=bisect_predicate,
    )
    return replace(status, bisect_witness=witness.to_dict())


def check_ci_status(
    repo_root: Path,
    *,
    branch: str = "HEAD",
    provider: StatusProvider | None = None,
    github_repo: str = "",
    bisect_good_ref: str = "",
    bisect_predicate: BisectPredicate | None = None,
) -> CIStatus:
    """Check CI status for *branch* HEAD, failing closed on errors."""
    head_sha = get_head_sha(repo_root, branch=branch)
    if not head_sha:
        return CIStatus(
            green=False,
            state="error",
            head_sha="",
            detail=f"Unable to resolve HEAD SHA for branch '{branch}'",
            source="git",
        )

    if provider is not None:
        try:
            status_result = provider(repo_root, head_sha)
        except Exception as exc:  # noqa: BLE001 - fail closed on any provider error
            return CIStatus(
                green=False,
                state="error",
                head_sha=head_sha,
                detail=f"CI status provider raised {type(exc).__name__}: {exc}",
                source="provider",
            )
        if not isinstance(status_result, CIStatus):
            return CIStatus(
                green=False,
                state="error",
                head_sha=head_sha,
                detail=(
                    "CI status provider returned non-CIStatus value "
                    f"({type(status_result).__name__})"
                ),
                source="provider",
            )
        return _maybe_attach_bisect_witness(
            repo_root,
            status_result,
            branch=branch,
            bisect_good_ref=bisect_good_ref,
            bisect_predicate=bisect_predicate,
        )

    repo = github_repo.strip() or resolve_github_repo(repo_root)
    if not repo:
        return CIStatus(
            green=False,
            state="error",
            head_sha=head_sha,
            detail="Unable to determine GitHub repository owner/repo for CI check",
            source="gh",
        )

    cache_allowed = not bisect_good_ref.strip()
    cache_key = (str(Path(repo_root).resolve()), repo, head_sha)
    if cache_allowed:
        cached_status = _CI_STATUS_CACHE.get(cache_key)
        if cached_status is not None and cached_status.state in _TERMINAL_CI_STATES:
            return cached_status

    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/{head_sha}/check-runs"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError as exc:
        return CIStatus(
            green=False,
            state="error",
            head_sha=head_sha,
            detail=f"gh invocation failed: {exc}",
            source="gh",
        )

    if proc.returncode != 0:
        return CIStatus(
            green=False,
            state="error",
            head_sha=head_sha,
            detail=(proc.stderr or proc.stdout).strip() or "gh api returned non-zero exit",
            source="gh",
        )

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return CIStatus(
            green=False,
            state="error",
            head_sha=head_sha,
            detail=f"Invalid JSON from gh api: {exc}",
            source="gh",
        )

    check_runs = payload.get("check_runs") if isinstance(payload, dict) else None
    if not isinstance(check_runs, list):
        return CIStatus(
            green=False,
            state="error",
            head_sha=head_sha,
            detail="Unexpected response shape from gh api (missing check_runs list)",
            source="gh",
        )

    total = len(check_runs)
    if total == 0:
        return CIStatus(
            green=False,
            state="pending",
            head_sha=head_sha,
            checks_total=0,
            checks_failed=0,
            detail="No check runs reported for commit",
            source="gh",
        )

    failed = 0
    pending = 0
    for idx, run in enumerate(check_runs):
        if not isinstance(run, dict):
            return CIStatus(
                green=False,
                state="error",
                head_sha=head_sha,
                checks_total=total,
                checks_failed=failed,
                detail=(
                    f"Malformed check_runs entry at index {idx} "
                    f"(expected dict, got {type(run).__name__})"
                ),
                source="gh",
            )
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status != "completed":
            pending += 1
        elif conclusion not in _GREEN_CONCLUSIONS:
            failed += 1

    if failed > 0:
        failure_status = CIStatus(
            green=False,
            state="failure",
            head_sha=head_sha,
            checks_total=total,
            checks_failed=failed,
            detail=f"{failed} of {total} check run(s) failed",
            source="gh",
        )
        if cache_allowed:
            _CI_STATUS_CACHE[cache_key] = failure_status
        return _maybe_attach_bisect_witness(
            repo_root,
            failure_status,
            branch=branch,
            bisect_good_ref=bisect_good_ref,
            bisect_predicate=bisect_predicate,
        )
    if pending > 0:
        return CIStatus(
            green=False,
            state="pending",
            head_sha=head_sha,
            checks_total=total,
            checks_failed=0,
            detail=f"{pending} of {total} check run(s) still pending",
            source="gh",
        )
    success_status = CIStatus(
        green=True,
        state="success",
        head_sha=head_sha,
        checks_total=total,
        checks_failed=0,
        detail=f"All {total} check run(s) green",
        source="gh",
    )
    if cache_allowed:
        _CI_STATUS_CACHE[cache_key] = success_status
    return success_status
