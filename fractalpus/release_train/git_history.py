# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Git history, conventional commit parsing, and semver helpers."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-zA-Z][a-zA-Z0-9_-]*)(?:\((?P<scope>[^)]+)\))?(?P<bang>!)?: (?P<desc>.+)$"
)
_PR_NUMBER_RE = re.compile(r"\(#(?P<pr>\d+)\)")
_SEMVER_TAG_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")
_GITHUB_REMOTE_RE = re.compile(
    r"(?:github\.com[:/])(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"


@dataclass(frozen=True)
class Semver:
    """Semantic version tuple (major.minor.patch)."""

    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    def bump(self, kind: str) -> Semver:
        if kind == "major":
            return Semver(self.major + 1, 0, 0)
        if kind == "minor":
            return Semver(self.major, self.minor + 1, 0)
        if kind == "patch":
            return Semver(self.major, self.minor, self.patch + 1)
        raise ValueError(f"Invalid semver bump kind: {kind!r}")

    def to_tuple(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)


@dataclass(frozen=True)
class ParsedCommit:
    """Structured representation of a git commit parsed as conventional commit."""

    sha: str
    short_sha: str
    subject: str
    body: str
    commit_type: str
    scope: str
    description: str
    breaking: bool
    pr_number: int | None
    author_date: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def parse_conventional_commit(
    subject: str,
    body: str = "",
    *,
    sha: str = "",
    author_date: str = "",
) -> ParsedCommit:
    """Parse a commit subject and body into a `ParsedCommit`."""
    clean_subject = subject.strip()
    clean_body = body.strip()

    match = _CONVENTIONAL_RE.match(clean_subject)
    if match:
        commit_type = match.group("type").lower()
        scope = (match.group("scope") or "").strip()
        description = match.group("desc").strip()
        bang = bool(match.group("bang"))
    else:
        commit_type = "other"
        scope = ""
        description = clean_subject
        bang = False

    breaking = bang or ("BREAKING CHANGE:" in clean_body) or ("BREAKING-CHANGE:" in clean_body)
    pr_match = _PR_NUMBER_RE.search(clean_subject)
    pr_number = int(pr_match.group("pr")) if pr_match else None

    short_sha = sha[:7] if sha else ""
    return ParsedCommit(
        sha=sha,
        short_sha=short_sha,
        subject=clean_subject,
        body=clean_body,
        commit_type=commit_type,
        scope=scope,
        description=description,
        breaking=breaking,
        pr_number=pr_number,
        author_date=author_date,
    )


def determine_bump_kind(commits: Sequence[ParsedCommit]) -> str:
    """Determine semver bump kind (`major`, `minor`, `patch`) from commits."""
    if any(c.breaking for c in commits):
        return "major"
    if any(c.commit_type == "feat" for c in commits):
        return "minor"
    return "patch"


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo_root), *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"git timed out after {timeout}s",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr=str(exc),
        )


def find_latest_tag(
    repo_root: Path,
    *,
    prefix: str = "v",
) -> tuple[str | None, Semver | None, str | None]:
    """Return `(tag_name, semver, iso_timestamp)` for the highest semver tag."""
    proc = _run_git(
        repo_root,
        [
            "for-each-ref",
            "refs/tags",
            "--format=%(refname:short)\x1f%(creatordate:iso-strict)",
        ],
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return (None, None, None)

    best: tuple[Semver, str, str] | None = None
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split(_FIELD_SEP, 1)
        tag_name = parts[0].strip()
        iso_ts = parts[1].strip() if len(parts) > 1 else ""
        if prefix and not tag_name.startswith(prefix):
            continue
        version_str = tag_name[len(prefix) :] if prefix else tag_name
        match = _SEMVER_TAG_RE.match(version_str)
        if not match:
            continue
        sv = Semver(
            int(match.group("major")),
            int(match.group("minor")),
            int(match.group("patch")),
        )
        if best is None or sv.to_tuple() > best[0].to_tuple():
            best = (sv, tag_name, iso_ts)

    if best is None:
        return (None, None, None)
    return (best[1], best[0], best[2] or None)


def list_unreleased_commits(
    repo_root: Path,
    *,
    since_tag: str | None = None,
    branch: str = "HEAD",
) -> list[ParsedCommit]:
    """List commits on *branch* since *since_tag* (or all commits if no tag)."""
    rev_range = f"{since_tag}..{branch}" if since_tag else branch
    fmt = f"%H{_FIELD_SEP}%s{_FIELD_SEP}%b{_FIELD_SEP}%aI{_RECORD_SEP}"
    proc = _run_git(
        repo_root,
        ["log", rev_range, f"--format={fmt}"],
    )
    if proc.returncode != 0 or not proc.stdout:
        return []

    commits: list[ParsedCommit] = []
    for raw_record in proc.stdout.split(_RECORD_SEP):
        record = raw_record.strip("\r\n")
        if not record:
            continue
        parts = record.split(_FIELD_SEP)
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else ""
        author_date = parts[3].strip() if len(parts) > 3 else ""
        if not subject:
            continue
        commits.append(
            parse_conventional_commit(
                subject,
                body,
                sha=sha,
                author_date=author_date,
            )
        )
    return commits


def compute_next_version(
    latest: Semver | None,
    commits: Sequence[ParsedCommit],
    *,
    prefix: str = "v",
) -> tuple[str, str]:
    """Compute `(next_tag, bump_kind)` from the latest semver and commits."""
    bump_kind = determine_bump_kind(commits)
    base = latest if latest is not None else Semver(0, 0, 0)
    next_sv = base.bump(bump_kind)
    return (f"{prefix}{next_sv}", bump_kind)


def get_head_sha(repo_root: Path, *, branch: str = "HEAD") -> str:
    """Return the full commit SHA for *branch*."""
    proc = _run_git(repo_root, ["rev-parse", branch])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def resolve_github_repo(repo_root: Path, *, remote: str = "origin") -> str:
    """Resolve `owner/repo` from git remote URL, returning empty string if unknown."""
    proc = _run_git(repo_root, ["remote", "get-url", remote])
    if proc.returncode != 0:
        return ""
    url = proc.stdout.strip()
    match = _GITHUB_REMOTE_RE.search(url)
    if not match:
        return ""
    return f"{match.group('owner')}/{match.group('repo')}"
