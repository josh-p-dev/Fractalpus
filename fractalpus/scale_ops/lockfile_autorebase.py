"""Deterministic S0 conflict resolver for mechanical lockfiles and managed doc regions."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

MECHANICAL_LOCKFILES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "Cargo.lock",
        "uv.lock",
        "poetry.lock",
        "pnpm-lock.yaml",
    }
)

_VALID_STRATEGIES: frozenset[str] = frozenset({"theirs", "ours"})

_CONFLICT_START_RE = re.compile(r"^<{7}(?: .*)?\r?\n?$")
_CONFLICT_BASE_RE = re.compile(r"^\|{7}(?: .*)?\r?\n?$")
_CONFLICT_SEP_RE = re.compile(r"^={7}\r?\n?$")
_CONFLICT_END_RE = re.compile(r"^>{7}(?: .*)?\r?\n?$")
_ANY_MARKER_RE = re.compile(r"^(?:<{7}|={7}|>{7})", re.MULTILINE)

_MANAGED_START_RE = re.compile(
    r"<!--\s*FRACTALPUS:(?P<kind>AUTOGEN:[A-Za-z0-9_.:-]+|MANAGED):START\s*-->"
)
_MANAGED_END_RE = re.compile(
    r"<!--\s*FRACTALPUS:(?P<kind>AUTOGEN:[A-Za-z0-9_.:-]+|MANAGED):END\s*-->"
)


@dataclass(frozen=True)
class FileResolution:
    """Resolution outcome for a single candidate file."""

    path: str
    action: str
    reason: str
    conflicts_found: int
    conflicts_resolved: int
    strategy: str
    kind: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True)
class AutorebaseReceipt:
    """Aggregate receipt returned by :func:`resolve_mechanical_conflicts`."""

    repo_path: str
    strategy: str
    dry_run: bool
    resolutions: tuple[FileResolution, ...]
    resolved_count: int
    skipped_count: int
    unchanged_count: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "repo_path": self.repo_path,
            "strategy": self.strategy,
            "dry_run": self.dry_run,
            "resolutions": [item.to_dict() for item in self.resolutions],
            "resolved_count": self.resolved_count,
            "skipped_count": self.skipped_count,
            "unchanged_count": self.unchanged_count,
        }


def _validate_strategy(strategy: str) -> None:
    if strategy not in _VALID_STRATEGIES:
        raise ValueError(
            f"Invalid strategy {strategy!r}; expected one of {sorted(_VALID_STRATEGIES)}"
        )


def is_mechanical_lockfile(path: str | Path) -> bool:
    """Return True if *path*'s basename is in :data:`MECHANICAL_LOCKFILES`."""
    return Path(path).name in MECHANICAL_LOCKFILES


def has_conflict_markers(text: str) -> bool:
    """Return True if *text* contains a git conflict marker at line start."""
    return bool(_ANY_MARKER_RE.search(text))


def _resolve_block(
    lines: list[str], start_idx: int, strategy: str
) -> tuple[list[str], int, bool]:
    """Parse and resolve a single conflict block starting at *start_idx*.

    Returns ``(chosen_lines, next_index, ok)``.
    """
    n = len(lines)
    i = start_idx + 1
    ours: list[str] = []
    theirs: list[str] = []
    state = "ours"

    while i < n:
        line = lines[i]
        if state == "ours":
            if _CONFLICT_BASE_RE.match(line):
                state = "base"
            elif _CONFLICT_SEP_RE.match(line):
                state = "theirs"
            elif _CONFLICT_START_RE.match(line) or _CONFLICT_END_RE.match(line):
                return [], i, False
            else:
                ours.append(line)
        elif state == "base":
            if _CONFLICT_SEP_RE.match(line):
                state = "theirs"
            elif _CONFLICT_START_RE.match(line) or _CONFLICT_END_RE.match(line):
                return [], i, False
            # Base lines are discarded when choosing ours or theirs.
        else:  # state == "theirs"
            if _CONFLICT_END_RE.match(line):
                chosen = theirs if strategy == "theirs" else ours
                return chosen, i + 1, True
            if _CONFLICT_START_RE.match(line) or _CONFLICT_SEP_RE.match(line):
                return [], i, False
            theirs.append(line)
        i += 1

    return [], n, False


def _update_managed_stack(line: str, stack: list[str]) -> tuple[list[str], bool]:
    """Update the open managed-region marker stack for *line*.

    Returns ``(new_stack, valid)``.
    """
    new_stack = list(stack)
    for m in _MANAGED_START_RE.finditer(line):
        new_stack.append(m.group("kind"))
    for m in _MANAGED_END_RE.finditer(line):
        kind = m.group("kind")
        if not new_stack or new_stack[-1] != kind:
            return stack, False
        new_stack.pop()
    return new_stack, True


def resolve_conflict_text(
    text: str, *, strategy: str = "theirs", allow_full_file: bool = False
) -> tuple[str, int, int, str]:
    """Resolve git conflict blocks in *text* deterministically.

    When *allow_full_file* is True, all conflict blocks are resolved. When False,
    only conflict blocks strictly enclosed inside matching
    ``FRACTALPUS:AUTOGEN:<NAME>`` or ``FRACTALPUS:MANAGED`` START/END marker
    comments are resolved; any conflict outside such a region fails closed and
    returns the original *text* with ``reason="non_mechanical_conflict"``.

    Returns ``(new_text, conflicts_found, conflicts_resolved, reason)``.
    """
    _validate_strategy(strategy)

    if not has_conflict_markers(text):
        return text, 0, 0, "no_conflicts"

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    n = len(lines)
    found = 0
    resolved = 0
    stack: list[str] = []

    while i < n:
        line = lines[i]
        if _CONFLICT_START_RE.match(line):
            found += 1
            if not allow_full_file and not stack:
                return text, found, 0, "non_mechanical_conflict"

            chosen, next_idx, ok = _resolve_block(lines, i, strategy)
            if not ok:
                return text, found, 0, "remaining_conflict_markers"

            out.extend(chosen)
            resolved += 1
            i = next_idx
            continue

        if _CONFLICT_SEP_RE.match(line) or _CONFLICT_END_RE.match(line):
            if not allow_full_file and not stack:
                return text, found, 0, "non_mechanical_conflict"
            return text, found, 0, "remaining_conflict_markers"

        if not allow_full_file:
            new_stack, valid = _update_managed_stack(line, stack)
            if not valid:
                return text, found, 0, "non_mechanical_conflict"
            stack = new_stack

        out.append(line)
        i += 1

    if found == 0:
        return text, 0, 0, "no_conflicts"

    if not allow_full_file and stack:
        return text, found, 0, "non_mechanical_conflict"

    new_text = "".join(out)
    if has_conflict_markers(new_text):
        return text, found, 0, "remaining_conflict_markers"

    return new_text, found, resolved, "resolved"


def _discover_conflicted_files(repo_path: Path) -> list[str]:
    """List unmerged files in *repo_path* via ``git diff --name-only --diff-filter=U``."""
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def resolve_mechanical_conflicts(
    repo_path: str | Path,
    paths: Sequence[str | Path] | None = None,
    *,
    strategy: str = "theirs",
    dry_run: bool = False,
) -> AutorebaseReceipt:
    """Resolve mechanical lockfile and managed-region conflicts in *repo_path*.

    Fails closed for non-mechanical files or any conflict outside valid
    ``FRACTALPUS:AUTOGEN:*`` / ``FRACTALPUS:MANAGED`` marker blocks.
    """
    _validate_strategy(strategy)
    root = Path(repo_path)

    if paths is None:
        raw_paths: Sequence[str | Path] = _discover_conflicted_files(root)
    else:
        raw_paths = paths

    resolutions: list[FileResolution] = []
    resolved_count = 0
    skipped_count = 0
    unchanged_count = 0

    for item in raw_paths:
        rel_str = str(item)
        target = Path(item)
        if not target.is_absolute():
            target = root / target

        if not target.exists() or not target.is_file():
            resolutions.append(
                FileResolution(
                    path=rel_str,
                    action="skipped",
                    reason="missing_file",
                    conflicts_found=0,
                    conflicts_resolved=0,
                    strategy=strategy,
                    kind="lockfile" if is_mechanical_lockfile(rel_str) else "non_mechanical",
                )
            )
            skipped_count += 1
            continue

        try:
            original_text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            resolutions.append(
                FileResolution(
                    path=rel_str,
                    action="skipped",
                    reason="unreadable_file",
                    conflicts_found=0,
                    conflicts_resolved=0,
                    strategy=strategy,
                    kind="lockfile" if is_mechanical_lockfile(rel_str) else "non_mechanical",
                )
            )
            skipped_count += 1
            continue

        lockfile = is_mechanical_lockfile(target)
        new_text, found, resolved, reason = resolve_conflict_text(
            original_text,
            strategy=strategy,
            allow_full_file=lockfile,
        )

        if found == 0 and reason == "no_conflicts":
            resolutions.append(
                FileResolution(
                    path=rel_str,
                    action="unchanged",
                    reason=reason,
                    conflicts_found=0,
                    conflicts_resolved=0,
                    strategy=strategy,
                    kind="lockfile" if lockfile else "non_mechanical",
                )
            )
            unchanged_count += 1
            continue

        if reason == "resolved" and resolved > 0:
            kind = "lockfile" if lockfile else "managed_region"
            if dry_run:
                action = "would_resolve"
            else:
                target.write_text(new_text, encoding="utf-8")
                action = "resolved"
            resolutions.append(
                FileResolution(
                    path=rel_str,
                    action=action,
                    reason=reason,
                    conflicts_found=found,
                    conflicts_resolved=resolved,
                    strategy=strategy,
                    kind=kind,
                )
            )
            resolved_count += 1
            continue

        resolutions.append(
            FileResolution(
                path=rel_str,
                action="skipped",
                reason=reason,
                conflicts_found=found,
                conflicts_resolved=0,
                strategy=strategy,
                kind="lockfile" if lockfile else "non_mechanical",
            )
        )
        skipped_count += 1

    return AutorebaseReceipt(
        repo_path=str(root),
        strategy=strategy,
        dry_run=dry_run,
        resolutions=tuple(resolutions),
        resolved_count=resolved_count,
        skipped_count=skipped_count,
        unchanged_count=unchanged_count,
    )
