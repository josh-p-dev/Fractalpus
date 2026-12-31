# cli-only-intentional: reason=rt2-release-train-ci-gate-consumer expiry=2027-06-30
"""Detached-worktree git regression bisector for release-train CI failures."""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

BisectPredicate = Sequence[str] | Callable[[Path], bool | tuple[bool, int]]


@dataclass(frozen=True)
class BisectWitness:
    """Structured result from a detached-worktree regression bisection."""

    ok: bool
    found: bool
    good_ref: str
    bad_ref: str
    first_bad_sha: str = ""
    first_bad_subject: str = ""
    changed_files: list[str] = field(default_factory=list)
    tested_commits: list[dict[str, Any]] = field(default_factory=list)
    worktree_cleaned: bool = True
    error: str = ""
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    timeout_seconds: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command silently in *cwd*."""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds,
        **windows_silent_subprocess_kwargs(),
    )


def _resolve_commit(repo_root: Path, ref: str) -> str:
    """Resolve *ref* to a full commit SHA, or return empty string on failure."""
    if not isinstance(ref, str):
        return ""
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-"):
        return ""
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"{cleaned}^{{commit}}"])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _evaluate_predicate(
    worktree_path: Path,
    sha: str,
    predicate: BisectPredicate,
    *,
    timeout_seconds: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Run *predicate* against *worktree_path* and return `(passed, record)`."""
    started = time.perf_counter()
    if callable(predicate):
        raw = predicate(worktree_path)
        if isinstance(raw, tuple):
            if (
                len(raw) != 2
                or not isinstance(raw[0], bool)
                or not isinstance(raw[1], int)
                or isinstance(raw[1], bool)
            ):
                raise ValueError(
                    "callable predicate tuple result must be (bool, int)"
                )
            passed = raw[0]
            exit_code = raw[1]
        else:
            passed = bool(raw)
            exit_code = 0 if passed else 1
    else:
        cmd = [str(part) for part in predicate]
        if not cmd:
            raise ValueError("predicate command sequence must not be empty")
        proc = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
            **windows_silent_subprocess_kwargs(),
        )
        passed = proc.returncode == 0
        exit_code = int(proc.returncode)

    duration_ms = round((time.perf_counter() - started) * 1000)
    record: dict[str, Any] = {
        "sha": sha,
        "passed": passed,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
    }
    return passed, record


def _commit_metadata(repo_root: Path, sha: str) -> tuple[str, list[str]]:
    """Return `(subject, changed_files)` for commit *sha*."""
    subj_proc = _run_git(repo_root, ["show", "-s", "--format=%s", sha])
    subject = subj_proc.stdout.strip() if subj_proc.returncode == 0 else ""

    files_proc = _run_git(
        repo_root,
        ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha],
    )
    changed_files = (
        sorted(line.strip() for line in files_proc.stdout.splitlines() if line.strip())
        if files_proc.returncode == 0
        else []
    )
    return subject, changed_files


def bisect_regression(
    repo_root: Path,
    *,
    good_ref: str,
    bad_ref: str = "HEAD",
    predicate: BisectPredicate,
    timeout_seconds: float | None = None,
) -> BisectWitness:
    """Bisect a regression between *good_ref* and *bad_ref* in a detached worktree."""
    root = Path(repo_root)
    timestamp = _utc_now_iso()

    if timeout_seconds is not None and (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or float(timeout_seconds) <= 0.0
    ):
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=str(good_ref),
            bad_ref=str(bad_ref),
            worktree_cleaned=True,
            error=f"timeout_seconds must be finite and > 0, got {timeout_seconds!r}",
            timestamp_utc=timestamp,
        )

    if not callable(predicate) and (
        isinstance(predicate, (str, bytes)) or not isinstance(predicate, Sequence) or len(predicate) == 0
    ):
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=str(good_ref),
            bad_ref=str(bad_ref),
            worktree_cleaned=True,
            error="predicate must be callable or a non-empty command sequence",
            timestamp_utc=timestamp,
        )

    if not root.exists() or not root.is_dir():
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=good_ref,
            bad_ref=bad_ref,
            worktree_cleaned=True,
            error=f"repo_root does not exist: {root}",
            timestamp_utc=timestamp,
        )

    good_sha = _resolve_commit(root, good_ref)
    if not good_sha:
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=good_ref,
            bad_ref=bad_ref,
            worktree_cleaned=True,
            error=f"Unable to resolve good_ref: {good_ref!r}",
            timestamp_utc=timestamp,
        )

    bad_sha = _resolve_commit(root, bad_ref)
    if not bad_sha:
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=good_ref,
            bad_ref=bad_ref,
            worktree_cleaned=True,
            error=f"Unable to resolve bad_ref: {bad_ref!r}",
            timestamp_utc=timestamp,
        )

    if good_sha == bad_sha:
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=good_ref,
            bad_ref=bad_ref,
            worktree_cleaned=True,
            error="good_ref and bad_ref resolve to the same commit",
            timestamp_utc=timestamp,
        )

    ancestor_proc = _run_git(
        root,
        ["merge-base", "--is-ancestor", good_sha, bad_sha],
        timeout_seconds=timeout_seconds,
    )
    if ancestor_proc.returncode != 0:
        return BisectWitness(
            ok=False,
            found=False,
            good_ref=good_ref,
            bad_ref=bad_ref,
            worktree_cleaned=True,
            error="good_ref is not an ancestor of bad_ref",
            timestamp_utc=timestamp,
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="fractalpus-bisect-"))
    worktree_added = False
    tested_commits: list[dict[str, Any]] = []
    witness: BisectWitness | None = None

    try:
        add_proc = _run_git(
            root,
            ["worktree", "add", "--detach", str(tmp_dir), bad_sha],
            timeout_seconds=timeout_seconds,
        )
        if add_proc.returncode != 0:
            err = (add_proc.stderr or add_proc.stdout).strip() or "git worktree add failed"
            witness = BisectWitness(
                ok=False,
                found=False,
                good_ref=good_ref,
                bad_ref=bad_ref,
                tested_commits=tested_commits,
                error=err,
                timestamp_utc=timestamp,
            )
        else:
            worktree_added = True
            bad_passed, bad_rec = _evaluate_predicate(
                tmp_dir, bad_sha, predicate, timeout_seconds=timeout_seconds
            )
            tested_commits.append(bad_rec)

            if bad_passed:
                witness = BisectWitness(
                    ok=True,
                    found=False,
                    good_ref=good_ref,
                    bad_ref=bad_ref,
                    tested_commits=tested_commits,
                    error="bad_ref passed verification predicate",
                    timestamp_utc=timestamp,
                )
            else:
                co_good = _run_git(
                    tmp_dir,
                    ["checkout", "--detach", good_sha],
                    timeout_seconds=timeout_seconds,
                )
                if co_good.returncode != 0:
                    err = (co_good.stderr or co_good.stdout).strip() or "git checkout good_ref failed"
                    witness = BisectWitness(
                        ok=False,
                        found=False,
                        good_ref=good_ref,
                        bad_ref=bad_ref,
                        tested_commits=tested_commits,
                        error=err,
                        timestamp_utc=timestamp,
                    )
                else:
                    good_passed, good_rec = _evaluate_predicate(
                        tmp_dir, good_sha, predicate, timeout_seconds=timeout_seconds
                    )
                    tested_commits.append(good_rec)

                    if not good_passed:
                        witness = BisectWitness(
                            ok=False,
                            found=False,
                            good_ref=good_ref,
                            bad_ref=bad_ref,
                            tested_commits=tested_commits,
                            error="good_ref failed verification predicate",
                            timestamp_utc=timestamp,
                        )
                    else:
                        rev_proc = _run_git(
                            root,
                            [
                                "rev-list",
                                "--first-parent",
                                "--reverse",
                                f"{good_sha}..{bad_sha}",
                            ],
                            timeout_seconds=timeout_seconds,
                        )
                        commits = [
                            line.strip()
                            for line in rev_proc.stdout.splitlines()
                            if line.strip()
                        ]
                        if rev_proc.returncode != 0 or not commits:
                            witness = BisectWitness(
                                ok=False,
                                found=False,
                                good_ref=good_ref,
                                bad_ref=bad_ref,
                                tested_commits=tested_commits,
                                error="No linear commits found between good_ref and bad_ref",
                                timestamp_utc=timestamp,
                            )
                        else:
                            lo = 0
                            hi = len(commits) - 1
                            checkout_error = ""
                            while lo < hi:
                                mid = (lo + hi) // 2
                                sha = commits[mid]
                                co_proc = _run_git(
                                    tmp_dir,
                                    ["checkout", "--detach", sha],
                                    timeout_seconds=timeout_seconds,
                                )
                                if co_proc.returncode != 0:
                                    checkout_error = (
                                        (co_proc.stderr or co_proc.stdout).strip()
                                        or f"git checkout failed for {sha}"
                                    )
                                    break
                                passed, rec = _evaluate_predicate(
                                    tmp_dir, sha, predicate, timeout_seconds=timeout_seconds
                                )
                                tested_commits.append(rec)
                                if passed:
                                    lo = mid + 1
                                else:
                                    hi = mid

                            if checkout_error:
                                witness = BisectWitness(
                                    ok=False,
                                    found=False,
                                    good_ref=good_ref,
                                    bad_ref=bad_ref,
                                    tested_commits=tested_commits,
                                    error=checkout_error,
                                    timestamp_utc=timestamp,
                                )
                            else:
                                first_bad_sha = commits[lo]
                                subject, changed_files = _commit_metadata(root, first_bad_sha)
                                witness = BisectWitness(
                                    ok=True,
                                    found=True,
                                    good_ref=good_ref,
                                    bad_ref=bad_ref,
                                    first_bad_sha=first_bad_sha,
                                    first_bad_subject=subject,
                                    changed_files=changed_files,
                                    tested_commits=tested_commits,
                                    timestamp_utc=timestamp,
                                )
    except Exception as exc:  # noqa: BLE001
        witness = BisectWitness(
            ok=False,
            found=False,
            good_ref=good_ref,
            bad_ref=bad_ref,
            tested_commits=tested_commits,
            error=f"predicate raised {type(exc).__name__}: {exc}",
            timestamp_utc=timestamp,
        )
    finally:
        if worktree_added:
            _run_git(root, ["worktree", "remove", "--force", str(tmp_dir)])
            _run_git(root, ["worktree", "prune"])
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        cleaned = not tmp_dir.exists()

    assert witness is not None
    return replace(witness, worktree_cleaned=cleaned)
