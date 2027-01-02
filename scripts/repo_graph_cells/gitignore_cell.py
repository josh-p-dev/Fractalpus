"""Layer 1: Root .gitignore matching, POSIX path normalization, and file walking."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .constants_cell import IGNORED_DIRS, _GitignoreRule


def _gitignore_glob_to_regex(pattern: str) -> str:
    """Convert a single gitignore glob segment (without leading/trailing ``/``) to regex."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern[i:] == "/**":
            out.append("/.*")
            i = n
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape("["))
                i += 1
            else:
                body = pattern[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                elif body.startswith("^"):
                    body = "\\" + body
                out.append(f"[{body}]")
                i = end + 1
        elif pattern[i] == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


def _strip_unescaped_trailing_ws(line: str) -> str:
    """Strip unescaped trailing spaces/tabs per gitignore rules."""
    end = len(line)
    while end > 0 and line[end - 1] in (" ", "\t"):
        bs_count = 0
        j = end - 2
        while j >= 0 and line[j] == "\\":
            bs_count += 1
            j -= 1
        if bs_count % 2 == 1:
            break
        end -= 1
    return line[:end]


class _GitignoreMatcher:
    """Pure-stdlib matcher for root ``.gitignore`` directory and glob patterns."""

    def __init__(self, rules: tuple[_GitignoreRule, ...] = ()) -> None:
        self._rules = rules

    def __bool__(self) -> bool:
        return bool(self._rules)

    @classmethod
    def from_text(cls, text: str) -> _GitignoreMatcher:
        rules: list[_GitignoreRule] = []
        for raw_line in text.splitlines():
            line = _strip_unescaped_trailing_ws(raw_line.rstrip("\r\n"))
            if not line:
                continue
            if line.startswith("#"):
                continue
            negated = False
            if line.startswith("!"):
                negated = True
                line = line[1:]
            elif line.startswith((r"\#", r"\!")):
                line = line[1:]
            if not line:
                continue
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
            if not line:
                continue
            anchored = line.startswith("/") or ("/" in line)
            if line.startswith("/"):
                line = line.lstrip("/")
            if not line:
                continue
            body_re = _gitignore_glob_to_regex(line)
            prefix = "^" if anchored else "(?:^|/)"
            try:
                compiled = re.compile(f"{prefix}{body_re}$")
            except re.error:
                continue
            rules.append(_GitignoreRule(regex=compiled, negated=negated, dir_only=dir_only))
        return cls(tuple(rules))

    def is_ignored(self, rel_posix: str, *, is_dir: bool = False) -> bool:
        """Return True if ``rel_posix`` (relative to repo root) is ignored."""
        if not self._rules:
            return False
        norm = rel_posix.replace("\\", "/").strip("/")
        if not norm:
            return False
        ignored = False
        for rule in self._rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.regex.search(norm):
                ignored = not rule.negated
        return ignored

    def is_ignored_path(self, rel_posix: str, *, is_dir: bool = False) -> bool:
        """Return True if ``rel_posix`` or any ancestor directory is ignored."""
        if not self._rules:
            return False
        norm = rel_posix.replace("\\", "/").strip("/")
        if not norm:
            return False
        parts = norm.split("/")
        for idx in range(1, len(parts)):
            ancestor = "/".join(parts[:idx])
            if self.is_ignored(ancestor, is_dir=True):
                return True
        return self.is_ignored(norm, is_dir=is_dir)


def _load_gitignore(repo_root: Path) -> _GitignoreMatcher:
    """Load root ``.gitignore`` from ``repo_root`` (empty matcher if absent)."""
    gitignore_path = repo_root / ".gitignore"
    try:
        if not gitignore_path.is_file():
            return _GitignoreMatcher()
        text = gitignore_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _GitignoreMatcher()
    return _GitignoreMatcher.from_text(text)


def _to_posix_rel(
    path: Path | str,
    repo_root: Path,
    *,
    gitignore: _GitignoreMatcher | None = None,
) -> str | None:
    """Normalize a path to POSIX rel_path under repo_root, or None if outside/ignored."""
    raw = Path(path)
    if raw.is_absolute():
        candidate = raw.resolve()
    else:
        candidate = (repo_root / raw).resolve()
    try:
        rel = candidate.relative_to(repo_root)
    except ValueError:
        return None
    parts = rel.parts
    if not parts:
        return None
    if any(part in IGNORED_DIRS for part in parts[:-1]):
        return None
    if parts[-1] in IGNORED_DIRS:
        return None
    rel_posix = "/".join(parts)
    matcher = _load_gitignore(repo_root) if gitignore is None else gitignore
    if matcher and matcher.is_ignored_path(rel_posix, is_dir=candidate.is_dir()):
        return None
    return rel_posix


def _walk_python_files(repo_root: Path) -> list[str]:
    """Return sorted POSIX relative paths for all Python files under repo_root."""
    gitignore = _load_gitignore(repo_root)
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        cur_dir = Path(dirpath)
        try:
            rel_dir = cur_dir.relative_to(repo_root)
            rel_dir_posix = "" if not rel_dir.parts else "/".join(rel_dir.parts)
        except ValueError:
            rel_dir_posix = ""
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in IGNORED_DIRS:
                continue
            child_rel = f"{rel_dir_posix}/{d}" if rel_dir_posix else d
            if gitignore.is_ignored(child_rel, is_dir=True):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            file_rel = f"{rel_dir_posix}/{fname}" if rel_dir_posix else fname
            if gitignore.is_ignored(file_rel, is_dir=False):
                continue
            results.append(file_rel)
    results.sort()
    return results
