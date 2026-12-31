# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""CI status gating via pluggable provider or GitHub CLI (`gh`)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .git_history import get_head_sha, resolve_github_repo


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

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


StatusProvider = Callable[[Path, str], CIStatus]

_GREEN_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


def check_ci_status(
    repo_root: Path,
    *,
    branch: str = "HEAD",
    provider: StatusProvider | None = None,
    github_repo: str = "",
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
        return provider(repo_root, head_sha)

    repo = github_repo.strip() or resolve_github_repo(repo_root)
    if not repo:
        return CIStatus(
            green=False,
            state="error",
            head_sha=head_sha,
            detail="Unable to determine GitHub repository owner/repo for CI check",
            source="gh",
        )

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
    for run in check_runs:
        if not isinstance(run, dict):
            continue
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status != "completed":
            pending += 1
        elif conclusion not in _GREEN_CONCLUSIONS:
            failed += 1

    if failed > 0:
        return CIStatus(
            green=False,
            state="failure",
            head_sha=head_sha,
            checks_total=total,
            checks_failed=failed,
            detail=f"{failed} of {total} check run(s) failed",
            source="gh",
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
    return CIStatus(
        green=True,
        state="success",
        head_sha=head_sha,
        checks_total=total,
        checks_failed=0,
        detail=f"All {total} check run(s) green",
        source="gh",
    )
