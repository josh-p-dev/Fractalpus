"""Pure-stdlib release train status and readiness report CLI.

Reuses canonical helpers from ``fractalpus.release_train`` without duplicating
its FSM logic.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from fractalpus.release_train import (
    PYPROJECT_VERSION_RE,
    _atomic_write_text,
    validate_semver,
)

USER_FACING_RE = re.compile(r"^(feat|fix|perf)(\([^)]*\))?!?:")
FIX_COMMIT_RE = re.compile(r"^fix(\([^)]*\))?!?:")
_COMMIT_TYPE_RE = re.compile(r"^([a-zA-Z]+)(?:\([^)]*\))?!?:")
_LOG_FORMAT = "%H%x1f%ct%x1f%cI%x1f%s"


def _normalize_tag_version(tag: str | None) -> str | None:
    if not tag:
        return None
    return tag[1:] if tag.startswith("v") else tag


def _read_pyproject_version(repo_root: Path) -> str | None:
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    text = pyproject_path.read_text(encoding="utf-8")
    match = PYPROJECT_VERSION_RE.search(text)
    if not match:
        return None
    version = match.group(2).strip()
    try:
        return validate_semver(version)
    except ValueError:
        return version or None


def _run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def parse_commits(log_output: str) -> list[dict[str, Any]]:
    """Parse git log lines formatted as ``%H\\x1f%ct\\x1f%cI\\x1f%s``."""
    commits: list[dict[str, Any]] = []
    for raw_line in log_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            continue
        sha, epoch_str, date_str, subject = parts
        try:
            epoch = int(epoch_str)
        except ValueError:
            continue
        type_match = _COMMIT_TYPE_RE.match(subject)
        commit_type = type_match.group(1).lower() if type_match else "other"
        commits.append(
            {
                "sha": sha,
                "epoch": epoch,
                "date": date_str,
                "subject": subject,
                "commit_type": commit_type,
            }
        )
    return commits


def compute_oldest_verified_fix_missing(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any] | None:
    """Return metadata for the oldest unreleased ``fix:`` commit, or ``None``."""
    fix_commits = [c for c in commits if FIX_COMMIT_RE.match(str(c.get("subject", "")))]
    if not fix_commits:
        return None
    oldest = min(fix_commits, key=lambda c: c["epoch"])
    ref_epoch = time.time() if now_epoch is None else now_epoch
    age_seconds = max(0.0, ref_epoch - float(oldest["epoch"]))
    age_hours = round(age_seconds / 3600.0, 2)
    age_days = round(age_seconds / 86400.0, 2)
    return {
        "sha": oldest["sha"],
        "date": oldest["date"],
        "subject": oldest["subject"],
        "age_hours": age_hours,
        "age_days": age_days,
        "provenance": "conventional_commit_heuristic",
    }


def compute_unreleased_user_facing_age(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Summarize count and age of unreleased ``feat:``, ``fix:``, and ``perf:`` commits."""
    user_facing = [
        c for c in commits if USER_FACING_RE.match(str(c.get("subject", "")))
    ]
    if not user_facing:
        return {
            "count": 0,
            "oldest_sha": None,
            "oldest_date": None,
            "oldest_subject": None,
            "age_hours": 0.0,
            "age_days": 0.0,
        }
    oldest = min(user_facing, key=lambda c: c["epoch"])
    ref_epoch = time.time() if now_epoch is None else now_epoch
    age_seconds = max(0.0, ref_epoch - float(oldest["epoch"]))
    return {
        "count": len(user_facing),
        "oldest_sha": oldest["sha"],
        "oldest_date": oldest["date"],
        "oldest_subject": oldest["subject"],
        "age_hours": round(age_seconds / 3600.0, 2),
        "age_days": round(age_seconds / 86400.0, 2),
    }


def compute_wheel_artifact_identity(
    *,
    wheel_dir: Path | str | None = None,
    public_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    """Compute SHA-256 identity of local wheel artifacts and compare to a public digest."""
    internal_wheels: list[dict[str, Any]] = []
    if wheel_dir is not None:
        wheel_path = Path(wheel_dir)
        if wheel_path.is_dir():
            for p in sorted(
                (item for item in wheel_path.glob("*.whl") if item.is_file()),
                key=lambda item: item.name,
            ):
                digest = hashlib.sha256()
                with p.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        digest.update(chunk)
                internal_wheels.append(
                    {
                        "filename": p.name,
                        "sha256": digest.hexdigest().lower(),
                        "size_bytes": p.stat().st_size,
                    }
                )
    normalized_public = (
        public_wheel_sha256.strip().lower()
        if public_wheel_sha256 and public_wheel_sha256.strip()
        else None
    )
    matches_public: bool | None = (
        None
        if normalized_public is None
        else any(w["sha256"] == normalized_public for w in internal_wheels)
    )
    return {
        "internal_wheels": internal_wheels,
        "public_wheel_sha256": normalized_public,
        "matches_public": matches_public,
    }


def compute_readiness_and_blockers(
    *,
    is_dirty: bool,
    pyproject_version: str | None,
    latest_tag: str | None,
    ahead_by: int | None,
    oldest_fix_missing: dict[str, Any] | None,
    tag_error: str | None = None,
    behind_by: int | None = None,
    version_error: str | None = None,
    extra_blockers: list[str] | None = None,
    target_version: str | None = None,
) -> dict[str, Any]:
    """Evaluate release readiness and return concrete blocker messages."""
    blockers: list[str] = list(extra_blockers) if extra_blockers else []
    if is_dirty:
        blockers.append("Working tree has uncommitted changes.")
    if version_error:
        blockers.append(f"Invalid version in pyproject.toml: {version_error}")
    elif not pyproject_version:
        blockers.append("Missing version in pyproject.toml.")
    if tag_error:
        blockers.append(f"Release tag error: {tag_error}")
    elif not latest_tag:
        blockers.append("No release tag found.")
    if pyproject_version and latest_tag:
        normalized_tag = _normalize_tag_version(latest_tag)
        if pyproject_version != normalized_tag:
            blockers.append(
                f"Version mismatch: pyproject.toml is {pyproject_version} "
                f"but latest tag is {latest_tag}."
            )
    if ahead_by and ahead_by > 0:
        blockers.append(
            f"Current ref is ahead of latest tag by {ahead_by} commit(s)."
        )
    if behind_by and behind_by > 0:
        blockers.append(
            f"Current ref is behind latest tag by {behind_by} commit(s)."
        )
    if oldest_fix_missing is not None:
        blockers.append(
            f"Unreleased fix commit present: {oldest_fix_missing['sha']} "
            f"({oldest_fix_missing['subject']})."
        )
    result: dict[str, Any] = {
        "ready": len(blockers) == 0,
        "verdict": "ready" if len(blockers) == 0 else "blocked",
        "blockers": blockers,
    }
    if target_version is not None:
        result["target_version"] = target_version
    return result


def compute_artifact_identity(
    *,
    head_sha: str | None,
    pyproject_version: str | None,
    branch: str | None,
    latest_tag: str | None,
    tag_commit_sha: str | None,
    ahead_by: int | None,
    behind_by: int | None = None,
) -> dict[str, Any]:
    """Compute internal vs. public release artifact identity and alignment."""
    normalized_tag = _normalize_tag_version(latest_tag)
    versions_match = bool(
        pyproject_version and normalized_tag and pyproject_version == normalized_tag
    )
    shas_match = bool(head_sha and tag_commit_sha and head_sha == tag_commit_sha)
    return {
        "internal": {
            "head_sha": head_sha,
            "pyproject_version": pyproject_version,
            "branch": branch,
        },
        "public": {
            "latest_tag": latest_tag,
            "tag_commit_sha": tag_commit_sha,
        },
        "ahead_by": ahead_by,
        "behind_by": behind_by,
        "is_ahead": bool(ahead_by and ahead_by > 0),
        "aligned": versions_match and shas_match,
    }


def collect_release_train_status(
    repo_root: Path | str,
    *,
    base_ref: str = "HEAD",
    latest_tag: str | None = None,
    now_epoch: float | None = None,
    target_version: str | None = None,
    wheel_dir: Path | str | None = None,
    public_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    """Collect a JSON-serializable release train status report for ``repo_root``."""
    root = Path(repo_root).resolve()
    extra_blockers: list[str] = []
    pyproject_version = _read_pyproject_version(root)
    version_error: str | None = None
    if pyproject_version is not None:
        try:
            validate_semver(pyproject_version)
        except ValueError as exc:
            version_error = str(exc)

    head_proc = _run_git(root, ["rev-parse", f"{base_ref}^{{commit}}"])
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
    if not head_sha:
        err = head_proc.stderr.strip() or f"could not resolve {base_ref}^{{commit}}"
        extra_blockers.append(f"Failed to resolve base_ref '{base_ref}': {err}")

    branch_proc = _run_git(root, ["branch", "--show-current"])
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    if branch == "":
        branch = None

    status_proc = _run_git(root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        is_dirty = False
        err = status_proc.stderr.strip() or "git status --porcelain failed"
        extra_blockers.append(f"Failed to check working tree status: {err}")
    else:
        is_dirty = bool(status_proc.stdout.strip())

    resolved_tag = latest_tag
    tag_error: str | None = None
    if resolved_tag is None:
        tag_proc = _run_git(
            root,
            [
                "describe",
                "--tags",
                "--match",
                "v[0-9]*.[0-9]*.[0-9]*",
                "--abbrev=0",
                base_ref,
            ],
        )
        if tag_proc.returncode == 0 and tag_proc.stdout.strip():
            resolved_tag = tag_proc.stdout.strip()
        else:
            tag_error = tag_proc.stderr.strip() or "no semver release tags reachable"

    tag_commit_sha: str | None = None
    ahead_by: int | None = None
    behind_by: int | None = None
    commits: list[dict[str, Any]] = []
    if resolved_tag:
        normalized_tag = _normalize_tag_version(resolved_tag)
        if normalized_tag:
            try:
                validate_semver(normalized_tag)
            except ValueError as exc:
                tag_error = str(exc)

        tag_sha_proc = _run_git(root, ["rev-parse", f"{resolved_tag}^{{commit}}"])
        if tag_sha_proc.returncode == 0 and tag_sha_proc.stdout.strip():
            tag_commit_sha = tag_sha_proc.stdout.strip()
        elif tag_error is None:
            tag_error = tag_sha_proc.stderr.strip() or f"invalid tag {resolved_tag}"

        ahead_proc = _run_git(root, ["rev-list", "--count", f"{resolved_tag}..{base_ref}"])
        if ahead_proc.returncode == 0 and ahead_proc.stdout.strip().isdigit():
            ahead_by = int(ahead_proc.stdout.strip())
        else:
            err = ahead_proc.stderr.strip() or f"git rev-list failed for {resolved_tag}..{base_ref}"
            extra_blockers.append(f"Failed to compute ahead_by count: {err}")

        behind_proc = _run_git(root, ["rev-list", "--count", f"{base_ref}..{resolved_tag}"])
        if behind_proc.returncode == 0 and behind_proc.stdout.strip().isdigit():
            behind_by = int(behind_proc.stdout.strip())
        else:
            err = behind_proc.stderr.strip() or f"git rev-list failed for {base_ref}..{resolved_tag}"
            extra_blockers.append(f"Failed to compute behind_by count: {err}")

        log_proc = _run_git(
            root,
            ["log", f"--format={_LOG_FORMAT}", f"{resolved_tag}..{base_ref}"],
        )
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)
        else:
            err = log_proc.stderr.strip() or f"git log failed for {resolved_tag}..{base_ref}"
            extra_blockers.append(f"Failed to read commit log since tag: {err}")

    wheel_identity = compute_wheel_artifact_identity(
        wheel_dir=wheel_dir,
        public_wheel_sha256=public_wheel_sha256,
    )
    if wheel_identity["matches_public"] is False:
        extra_blockers.append(
            f"Wheel artifact SHA-256 mismatch: expected {wheel_identity['public_wheel_sha256']}, "
            f"found {len(wheel_identity['internal_wheels'])} wheel(s)."
        )

    oldest_fix_missing = compute_oldest_verified_fix_missing(commits, now_epoch=now_epoch)
    user_facing_age = compute_unreleased_user_facing_age(commits, now_epoch=now_epoch)
    readiness = compute_readiness_and_blockers(
        is_dirty=is_dirty,
        pyproject_version=pyproject_version,
        latest_tag=resolved_tag,
        ahead_by=ahead_by,
        oldest_fix_missing=oldest_fix_missing,
        tag_error=tag_error,
        behind_by=behind_by,
        version_error=version_error,
        extra_blockers=extra_blockers,
        target_version=target_version,
    )
    identity = compute_artifact_identity(
        head_sha=head_sha,
        pyproject_version=pyproject_version,
        branch=branch,
        latest_tag=resolved_tag,
        tag_commit_sha=tag_commit_sha,
        ahead_by=ahead_by,
        behind_by=behind_by,
    )
    identity["wheel"] = wheel_identity

    report: dict[str, Any] = {
        "repo_root": str(root),
        "base_ref": base_ref,
        "latest_tag": resolved_tag,
        "oldest_verified_fix_missing": oldest_fix_missing,
        "unreleased_user_facing_age": user_facing_age,
        "readiness_and_blockers": readiness,
        "artifact_identity": identity,
        "commits_since_tag_count": len(commits),
    }
    if target_version is not None:
        report["target_version"] = target_version
    return report


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Report release train status, unreleased commit ages, and readiness blockers."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the report as JSON to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root (default: .).",
    )
    parser.add_argument(
        "--base-ref",
        default="HEAD",
        help="Git ref to compare against the latest release tag (default: HEAD).",
    )
    parser.add_argument(
        "--latest-tag",
        default=None,
        help="Override the latest release tag instead of auto-detecting.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to atomically write the JSON report.",
    )
    parser.add_argument(
        "--target-version",
        default=None,
        help="Optional target release version to include in the report.",
    )
    parser.add_argument(
        "--wheel-dir",
        default=None,
        help="Optional directory containing built *.whl artifacts to hash.",
    )
    parser.add_argument(
        "--public-wheel-sha256",
        default=None,
        help="Optional expected SHA-256 hex digest of the public wheel artifact.",
    )
    return parser


def _format_summary(report: dict[str, Any]) -> str:
    readiness = report["readiness_and_blockers"]
    identity = report["artifact_identity"]
    uf = report["unreleased_user_facing_age"]
    wheel = identity.get("wheel") or {}
    lines = [
        f"repo_root: {report['repo_root']}",
        f"base_ref: {report['base_ref']} | latest_tag: {report['latest_tag']}",
        f"aligned: {identity['aligned']} | ahead_by: {identity['ahead_by']} | commits_since_tag: {report['commits_since_tag_count']}",
        f"unreleased_user_facing: {uf['count']} (oldest age_days={uf['age_days']})",
        f"ready: {readiness['ready']} | verdict: {readiness['verdict']}",
    ]
    if "target_version" in report:
        lines.append(f"target_version: {report['target_version']}")
    if wheel.get("matches_public") is not None:
        lines.append(f"wheel_matches_public: {wheel['matches_public']}")
    for blocker in readiness["blockers"]:
        lines.append(f"  - blocker: {blocker}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    report = collect_release_train_status(
        args.repo_root,
        base_ref=args.base_ref,
        latest_tag=args.latest_tag,
        target_version=args.target_version,
        wheel_dir=args.wheel_dir,
        public_wheel_sha256=args.public_wheel_sha256,
    )
    rendered_json = json.dumps(report, indent=2) + "\n"
    if args.output:
        _atomic_write_text(Path(args.output), rendered_json)
    if args.json_output:
        print(rendered_json, end="")
    else:
        print(_format_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
