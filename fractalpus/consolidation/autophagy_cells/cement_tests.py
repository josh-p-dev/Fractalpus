"""Cement-test detector for Layer 4 Sleep Autophagy."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

from ._common import (
    _BUGFIX_SUBJECT_RE,
    _COMMIT_SENTINEL,
    _GIT_TIMEOUT_SECONDS,
    _f,
    _is_test_path,
    _normalize_relpath,
)


def _parse_git_numstat(output: str) -> list[tuple[str, str, list[tuple[str, int]]]]:
    commits: list[tuple[str, str, list[tuple[str, int]]]] = []
    cur_sha: str | None = None
    cur_subject = ""
    cur_files: list[tuple[str, int]] = []

    for line in output.splitlines():
        if line.startswith(_COMMIT_SENTINEL):
            if cur_sha is not None:
                commits.append((cur_sha, cur_subject, cur_files))
            payload = line[len(_COMMIT_SENTINEL) :]
            if "\x1f" in payload:
                cur_sha, cur_subject = payload.split("\x1f", 1)
            else:
                cur_sha, cur_subject = payload, ""
            cur_files = []
            continue
        if cur_sha is None or not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_s, deleted_s, path_s = parts
        added = 0 if added_s == "-" else (int(added_s) if added_s.isdigit() else 0)
        deleted = 0 if deleted_s == "-" else (int(deleted_s) if deleted_s.isdigit() else 0)
        cur_files.append((_f("_normalize_relpath", _normalize_relpath)(path_s), added + deleted))

    if cur_sha is not None:
        commits.append((cur_sha, cur_subject, cur_files))
    return commits


def detect_cement_tests(
    repo_root: Path | str,
    *,
    max_commits: int = 120,
    churn_threshold: float = 0.5,
    min_commits: int = 3,
    min_unrelated_commits: int = 2,
    include_deleted: bool = False,
) -> dict[str, Any]:
    """Detect test files frequently churned alongside unrelated refactors."""
    root = Path(repo_root)
    warnings: list[str] = []
    cmd = [
        "git",
        "log",
        "--no-renames",
        "--numstat",
        f"--format={_COMMIT_SENTINEL}%H%x1f%s",
        "-n",
        str(int(max_commits)),
    ]
    try:
        proc = _f("subprocess", subprocess).run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        warnings.append("git executable not found on PATH")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }
    except subprocess.TimeoutExpired:
        warnings.append(f"git log timed out after {_GIT_TIMEOUT_SECONDS}s")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }
    except OSError as exc:
        warnings.append(f"git invocation failed: {exc}")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        warnings.append(stderr or f"git log exited with status {proc.returncode}")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }

    commits = _f("_parse_git_numstat", _parse_git_numstat)(proc.stdout or "")
    stats: dict[str, dict[str, Any]] = {}

    for _sha, subject, files in commits:
        if not files:
            continue
        is_bugfix = bool(_BUGFIX_SUBJECT_RE.search(subject))
        test_files = [(p, c) for p, c in files if _f("_is_test_path", _is_test_path)(p)]
        if not test_files:
            continue
        non_test_paths = [p for p, _ in files if not _f("_is_test_path", _is_test_path)(p)]

        for test_path, churn in test_files:
            entry = stats.setdefault(
                test_path,
                {
                    "commits_touched": 0,
                    "unrelated_refactor_commits": 0,
                    "bugfix_commits": 0,
                    "lines_churned": 0,
                    "cochanged": set(),
                },
            )
            entry["commits_touched"] += 1
            entry["lines_churned"] += churn
            if is_bugfix:
                entry["bugfix_commits"] += 1
            elif non_test_paths:
                entry["unrelated_refactor_commits"] += 1
                entry["cochanged"].update(non_test_paths)

    all_metrics: list[dict[str, Any]] = []
    cement_tests: list[dict[str, Any]] = []
    deleted_test_files_skipped = 0
    for test_path, entry in stats.items():
        if not include_deleted and not (root / test_path).is_file():
            deleted_test_files_skipped += 1
            continue
        touched = int(entry["commits_touched"])
        unrelated = int(entry["unrelated_refactor_commits"])
        bugfix = int(entry["bugfix_commits"])
        churn_ratio = round(unrelated / touched, 4) if touched > 0 else 0.0
        severity = "P1" if (churn_ratio >= 0.75 and touched >= 4) else "P2"
        flagged = (
            touched >= min_commits
            and unrelated >= min_unrelated_commits
            and churn_ratio >= churn_threshold
        )
        reason = (
            f"touched in {unrelated}/{touched} unrelated refactor commits "
            f"(ratio={churn_ratio:.2f}, bugfix_commits={bugfix})"
        )
        record = {
            "path": test_path,
            "commits_touched": touched,
            "unrelated_refactor_commits": unrelated,
            "bugfix_commits": bugfix,
            "churn_ratio": churn_ratio,
            "lines_churned": int(entry["lines_churned"]),
            "cochanged_source_files": sorted(entry["cochanged"]),
            "severity": severity,
            "reason": reason,
            "flagged": flagged,
        }
        all_metrics.append(record)
        if flagged:
            cement_tests.append(record)

    def sort_key(item: dict[str, Any]) -> tuple[float, int, str]:
        return (-item["churn_ratio"], -item["commits_touched"], item["path"])

    all_metrics.sort(key=sort_key)
    cement_tests.sort(key=sort_key)

    return {
        "commits_scanned": len(commits),
        "test_files_seen": len(all_metrics),
        "deleted_test_files_skipped": deleted_test_files_skipped,
        "flagged_count": len(cement_tests),
        "cement_tests": cement_tests,
        "all_test_metrics": all_metrics,
        "git_available": True,
        "warnings": warnings,
    }
