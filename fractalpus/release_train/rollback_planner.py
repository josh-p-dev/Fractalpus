# cli-only-intentional: reason=operator-invoked rollback-plan CLI until canary monitor hooks into RT-3 (Epic #5718) expiry=2027-06-30
"""Deterministic non-destructive rollback & hotfix planner for release-train canaries."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")

_DESTRUCTIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "force-push (--force / -f / --force-with-lease / --force-if-includes)",
        re.compile(
            r"\bgit\s+push\b[^\n]*?(?:--force(?:-with-lease|-if-includes)?|\s-f(?:\s|$))",
            re.IGNORECASE,
        ),
    ),
    (
        "force-push via refspec (+ref)",
        re.compile(r"\bgit\s+push\b[^\n]*?\s\+\S+", re.IGNORECASE),
    ),
    (
        "history-rewrite (git reset --hard)",
        re.compile(r"\bgit\s+reset\b[^\n]*?--hard\b", re.IGNORECASE),
    ),
    (
        "history-rewrite (git rebase)",
        re.compile(r"\bgit\s+rebase\b", re.IGNORECASE),
    ),
    (
        "history-rewrite (git filter-branch)",
        re.compile(r"\bgit\s+filter-branch\b", re.IGNORECASE),
    ),
    (
        "history-rewrite (git filter-repo)",
        re.compile(r"\bgit\s+filter-repo\b", re.IGNORECASE),
    ),
    (
        "history-rewrite (git commit --amend)",
        re.compile(r"\bgit\s+commit\b[^\n]*?--amend\b", re.IGNORECASE),
    ),
    (
        "hook-bypass (--no-verify)",
        re.compile(r"(?:^|\s)--no-verify(?:\s|$)", re.IGNORECASE),
    ),
    (
        "direct-main-push (git push targeting main)",
        re.compile(
            r"\bgit\s+push\b[^\n]*?(?:\s(?:origin\s+)?(?:[^\s:]+:)?(?:refs/heads/)?main(?:\s|$))",
            re.IGNORECASE,
        ),
    ),
)

_FORBIDDEN_BRANCH_NAMES = frozenset({"main", "master", "origin/main", "origin/master"})


class DestructivePlanError(ValueError):
    """Raised when a rollback plan contains forbidden destructive git commands."""


@dataclass(frozen=True)
class RollbackStep:
    """Single deterministic step in a non-destructive rollback plan."""

    index: int
    phase: str
    title: str
    command: str
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "phase": self.phase,
            "title": self.title,
            "command": self.command,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class AffectedArtifacts:
    """Artifacts impacted by the bad release commit(s)."""

    python_wheel: bool
    native_blood_binary: bool
    downstream_workspaces: tuple[str, ...]
    changed_files: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "python_wheel": self.python_wheel,
            "native_blood_binary": self.native_blood_binary,
            "downstream_workspaces": list(self.downstream_workspaces),
            "changed_files": list(self.changed_files),
        }


@dataclass(frozen=True)
class RollbackPlan:
    """Auditable, deterministic, non-destructive forward-revert hotfix plan."""

    bad_shas: tuple[str, ...]
    release_tag: str | None
    next_release_tag: str
    hotfix_branch: str
    affected: AffectedArtifacts
    steps: tuple[RollbackStep, ...]
    non_destructive_verified: bool = True
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "bad_shas": list(self.bad_shas),
            "release_tag": self.release_tag,
            "next_release_tag": self.next_release_tag,
            "hotfix_branch": self.hotfix_branch,
            "affected": self.affected.to_dict(),
            "steps": [step.to_dict() for step in self.steps],
            "non_destructive_verified": self.non_destructive_verified,
        }


def _normalize_shas(bad_shas: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(bad_shas, str):
        raw_list = [bad_shas]
    elif isinstance(bad_shas, Sequence) and not isinstance(bad_shas, (bytes, bytearray)):
        raw_list = list(bad_shas)
    else:
        raise TypeError(
            "bad_shas must be a commit SHA string or a sequence of commit SHA strings."
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in raw_list:
        if not isinstance(raw, str):
            raise TypeError(
                f"Invalid commit SHA type {type(raw).__name__}: expected string."
            )
        sha = raw.strip()
        if not sha:
            raise ValueError("Commit SHA entry cannot be empty or whitespace.")
        if not _SHA_RE.match(sha):
            raise ValueError(
                f"Invalid commit SHA {sha!r}: expected 7-40 hexadecimal characters."
            )
        lowered = sha.lower()
        if lowered not in seen:
            seen.add(lowered)
            cleaned.append(lowered)
    if not cleaned:
        raise ValueError("At least one valid bad commit SHA is required.")
    return tuple(sorted(cleaned))


def _compute_next_release_tag(release_tag: str | None) -> str:
    if not release_tag:
        return "vX.Y.Z+1"
    match = _SEMVER_TAG_RE.match(release_tag.strip())
    if not match:
        return "vX.Y.Z+1"
    major, minor, patch = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return f"v{major}.{minor}.{patch + 1}"


def inspect_commit_changed_files(sha: str, repo_root: Path) -> list[str]:
    """Return changed file paths for a commit SHA via git diff-tree."""
    if not _SHA_RE.match(sha):
        raise ValueError(f"Invalid commit SHA {sha!r}.")
    proc = subprocess.run(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", sha],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"git diff-tree failed for {sha} (exit={proc.returncode}): {err}"
        )
    return [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]


def identify_affected_artifacts(
    changed_files: Sequence[str] | None = None,
    downstream_workspaces: Sequence[str] | None = None,
) -> AffectedArtifacts:
    """Classify which release artifacts are impacted by the changed files."""
    normalized_files = tuple(
        sorted({str(f).strip().replace("\\", "/") for f in (changed_files or ()) if str(f).strip()})
    )
    normalized_workspaces = tuple(
        sorted({str(w).strip() for w in (downstream_workspaces or ()) if str(w).strip()})
    )

    python_wheel = False
    native_blood_binary = False

    for path in normalized_files:
        basename = path.rsplit("/", 1)[-1]
        if (
            path == "pyproject.toml"
            or (path.startswith("fractalpus/") and path.endswith(".py"))
            or (path.startswith("scripts/") and path.endswith(".py"))
        ):
            python_wheel = True
        if (
            path.startswith("fractalpus-native/")
            or path.endswith(".blood")
            or basename == "Cargo.toml"
        ):
            native_blood_binary = True

    return AffectedArtifacts(
        python_wheel=python_wheel,
        native_blood_binary=native_blood_binary,
        downstream_workspaces=normalized_workspaces,
        changed_files=normalized_files,
    )


def find_destructive_violations(plan: RollbackPlan) -> list[str]:
    """Return a list of safety violations for any destructive git operations in plan."""
    violations: list[str] = []
    if not plan.hotfix_branch or not plan.hotfix_branch.strip():
        violations.append("hotfix_branch is required and cannot be empty.")
    elif plan.hotfix_branch.strip().lower() in _FORBIDDEN_BRANCH_NAMES:
        violations.append(
            f"hotfix_branch {plan.hotfix_branch!r} targets protected branch directly."
        )
    if not plan.bad_shas:
        violations.append("bad_shas is required and cannot be empty.")
    else:
        seen_shas: set[str] = set()
        for raw_sha in plan.bad_shas:
            if not isinstance(raw_sha, str):
                violations.append(
                    f"bad_shas entry {raw_sha!r} must be a string."
                )
                continue
            sha = raw_sha.strip()
            if not sha:
                violations.append("bad_shas entry cannot be empty or whitespace.")
                continue
            if not _SHA_RE.match(sha):
                violations.append(
                    f"bad_shas entry {raw_sha!r} is not a valid 7-40 hex commit SHA."
                )
                continue
            lowered = sha.lower()
            if lowered in seen_shas:
                violations.append(f"bad_shas contains duplicate commit SHA {lowered!r}.")
            else:
                seen_shas.add(lowered)
    if not plan.steps:
        violations.append("rollback plan must contain at least one step.")
    seen_indices: set[int] = set()
    for step in plan.steps:
        if isinstance(step.index, bool) or not isinstance(step.index, int) or step.index < 1:
            violations.append(
                f"step {step.index!r} ({step.title}): index must be a positive integer."
            )
        elif step.index in seen_indices:
            violations.append(
                f"step {step.index} ({step.title}): duplicate step index."
            )
        else:
            seen_indices.add(step.index)
        if not str(step.phase or "").strip():
            violations.append(f"step {step.index}: phase is required.")
        if not str(step.title or "").strip():
            violations.append(f"step {step.index}: title is required.")
        if not str(step.rationale or "").strip():
            violations.append(f"step {step.index}: rationale is required.")
        cmd = str(step.command or "").strip()
        if not cmd:
            violations.append(f"step {step.index} ({step.title}): command is required.")
            continue
        for label, pattern in _DESTRUCTIVE_PATTERNS:
            if pattern.search(cmd):
                violations.append(f"step {step.index} ({step.title}): forbidden {label} in {cmd!r}")
    return violations


def validate_non_destructive_plan(plan: RollbackPlan) -> bool:
    """Strictly reject any rollback plan containing destructive git commands."""
    violations = find_destructive_violations(plan)
    if violations:
        joined = "; ".join(violations)
        raise DestructivePlanError(f"Non-destructive rollback policy violated: {joined}")
    return True


def build_rollback_plan(
    bad_shas: str | Sequence[str],
    *,
    release_tag: str | None = None,
    changed_files: Sequence[str] | None = None,
    downstream_workspaces: Sequence[str] | None = None,
    inspect_git: bool = False,
    repo_root: Path | str | None = None,
) -> RollbackPlan:
    """Synthesize a deterministic, non-destructive forward-revert hotfix plan."""
    shas = _normalize_shas(bad_shas)
    collected_files: list[str] = list(changed_files or ())

    if inspect_git:
        root = Path(repo_root) if repo_root is not None else Path(".")
        for sha in shas:
            collected_files.extend(inspect_commit_changed_files(sha, root))

    affected = identify_affected_artifacts(
        changed_files=collected_files,
        downstream_workspaces=downstream_workspaces,
    )

    short_primary = shas[0][:8]
    hotfix_branch = (
        f"hotfix/revert-{short_primary}"
        if len(shas) == 1
        else f"hotfix/revert-{short_primary}-plus-{len(shas) - 1}"
    )
    next_release_tag = _compute_next_release_tag(release_tag)
    sha_summary = ", ".join(s[:8] for s in shas)

    steps: list[RollbackStep] = []

    def _add(phase: str, title: str, command: str, rationale: str) -> None:
        steps.append(
            RollbackStep(
                index=len(steps) + 1,
                phase=phase,
                title=title,
                command=command,
                rationale=rationale,
            )
        )

    _add(
        "prepare",
        "Fetch latest origin/main",
        "git fetch origin main",
        "Ensure the hotfix branch starts from the current remote main tip without rewriting history.",
    )
    _add(
        "prepare",
        f"Create non-destructive hotfix branch {hotfix_branch}",
        f"git checkout -b {hotfix_branch} origin/main",
        "Isolate forward-revert commits on a dedicated hotfix branch instead of committing on main.",
    )

    for sha in shas:
        _add(
            "revert",
            f"Forward-revert commit {sha[:8]}",
            f"git revert --no-edit {sha}",
            "Record an auditable forward-revert commit preserving git history.",
        )

    if affected.python_wheel:
        _add(
            "verify",
            "Verify Python wheel package & tests",
            "pytest -q && ruff check fractalpus tests",
            "Confirm Python package behavior and lint gates pass after forward-revert.",
        )
    if affected.native_blood_binary:
        _add(
            "verify",
            "Verify native Blood binary build & tests",
            "cargo test --manifest-path fractalpus-native/Cargo.toml",
            "Confirm native Blood crate builds and passes tests after forward-revert.",
        )
    if not affected.python_wheel and not affected.native_blood_binary:
        _add(
            "verify",
            "Run baseline verification suite",
            "pytest -q",
            "Confirm baseline tests pass after forward-revert.",
        )

    _add(
        "publish",
        f"Push hotfix branch {hotfix_branch}",
        f"git push -u origin {hotfix_branch}",
        "Publish hotfix branch via standard fast-forward push with hooks enabled.",
    )
    tag_note = f"release {release_tag}" if release_tag else "untagged release"
    _add(
        "publish",
        "Open hotfix PR targeting main",
        (
            f'gh pr create --base main --head {hotfix_branch} '
            f'--title "hotfix: revert {sha_summary}" '
            f'--body "Non-destructive forward-revert of {sha_summary} ({tag_note})."'
        ),
        "Route hotfix through standard PR review and CI checks before merging.",
    )
    _add(
        "release",
        "Merge hotfix PR and fast-forward local main",
        "gh pr merge --squash --delete-branch && git checkout main && git pull --ff-only origin main",
        "Merge green hotfix PR and synchronize local main via fast-forward pull.",
    )
    _add(
        "release",
        f"Cut corrective micro-release {next_release_tag}",
        "fractalpus release-train run --execute --push-tag",
        f"Publish corrective forward micro-release ({next_release_tag}) superseding the degraded canary.",
    )

    for ws in affected.downstream_workspaces:
        _add(
            "downstream",
            f"Upgrade downstream workspace {ws}",
            f"fractalpus upgrade --repo-root {ws} --target-tag {next_release_tag}",
            f"Re-pin downstream enrolled workspace {ws} to corrective release {next_release_tag}.",
        )

    plan = RollbackPlan(
        bad_shas=shas,
        release_tag=release_tag,
        next_release_tag=next_release_tag,
        hotfix_branch=hotfix_branch,
        affected=affected,
        steps=tuple(steps),
        non_destructive_verified=True,
    )
    validate_non_destructive_plan(plan)
    return plan


def render_rollback_checklist(plan: RollbackPlan) -> str:
    """Render a RollbackPlan as a plain-English Markdown checklist."""
    validate_non_destructive_plan(plan)
    lines: list[str] = [
        f"# Non-Destructive Rollback & Hotfix Plan ({plan.hotfix_branch})",
        "",
        f"- **Bad Commit(s):** {', '.join(f'`{s}`' for s in plan.bad_shas)}",
        f"- **Degraded Release Tag:** `{plan.release_tag or 'untagged'}`",
        f"- **Target Corrective Release:** `{plan.next_release_tag}`",
        f"- **Hotfix Branch:** `{plan.hotfix_branch}`",
        f"- **Affected Python Wheel:** {'yes' if plan.affected.python_wheel else 'no'}",
        f"- **Affected Native Blood Binary:** {'yes' if plan.affected.native_blood_binary else 'no'}",
        (
            f"- **Affected Downstream Workspaces:** "
            f"{', '.join(plan.affected.downstream_workspaces) if plan.affected.downstream_workspaces else 'none'}"
        ),
        "",
        "## Execution Checklist",
        "",
    ]
    for step in plan.steps:
        lines.append(f"- [ ] **Step {step.index} ({step.phase}):** {step.title}")
        lines.append(f"  - Rationale: {step.rationale}")
        if step.command:
            lines.append("  ```sh")
            lines.append(f"  {step.command}")
            lines.append("  ```")
    return "\n".join(lines) + "\n"


__all__ = [
    "AffectedArtifacts",
    "DestructivePlanError",
    "RollbackPlan",
    "RollbackStep",
    "build_rollback_plan",
    "find_destructive_violations",
    "identify_affected_artifacts",
    "inspect_commit_changed_files",
    "render_rollback_checklist",
    "validate_non_destructive_plan",
]
