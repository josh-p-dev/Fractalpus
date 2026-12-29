"""Pure-stdlib Developer Daily-Drivers SmartScripts pack (`dev/*`).

All 6 handlers are deterministic (System-0), pure Python 3.10+ stdlib, and use
``windows_silent_subprocess_kwargs()`` for every subprocess invocation.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:  # Python 3.11+
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

CATEGORY = "dev"
COST_TIER = "s0_deterministic"

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".ops",
        "venv",
        ".venv",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
    }
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_or_stripe_key", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("github_pat", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

_TODO_PATTERN = re.compile(r"\b(TODO|FIXME)\b[:\s-]*(.*)")

_CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?:\s*(?P<desc>.+)$"
)

_SECTION_MAP = {
    "feat": "Features",
    "fix": "Fixes",
    "docs": "Docs",
    "chore": "Chores",
    "ci": "Chores",
    "build": "Chores",
    "refactor": "Chores",
    "perf": "Chores",
    "test": "Chores",
    "style": "Chores",
}


def _run_git(
    repo_root: Path,
    args: Sequence[str],
    *,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    """Run a git command silently with UTF-8 decoding."""
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _envelope(
    *,
    ok: bool,
    pack_id: str,
    repo_root: Path,
    summary: str,
    findings: list[dict[str, Any]],
    metrics: dict[str, Any],
    markdown: str,
    started_at: float,
) -> dict[str, Any]:
    elapsed_ms = round(max(0.0, (time.perf_counter() - started_at) * 1000.0), 2)
    return {
        "ok": ok,
        "pack_id": pack_id,
        "category": CATEGORY,
        "cost_tier": COST_TIER,
        "repo_root": str(repo_root),
        "summary": summary,
        "findings": findings,
        "metrics": metrics,
        "markdown": markdown,
        "elapsed_ms": elapsed_ms,
    }


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` into structured records."""
    worktrees: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                worktrees.append(current)
                current = {}
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current["branch_ref"] = ref
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/") :]
            else:
                current["branch"] = ref
        elif line == "bare":
            current["bare"] = True
        elif line == "detached":
            current["detached"] = True
        elif line.startswith("locked"):
            current["locked"] = True
        elif line.startswith("prunable"):
            current["prunable"] = True
    if current:
        worktrees.append(current)
    return worktrees


# ---------------------------------------------------------------------------
# 1. dev-morning-brief
# ---------------------------------------------------------------------------


def run_dev_morning_brief(
    repo_root: str | Path = ".",
    since_hours: int = 24,
) -> dict[str, Any]:
    """Collect recent commits, branch/dirty state, worktrees, and recent TODOs."""
    started = time.perf_counter()
    root = Path(repo_root).resolve()
    hours = max(1, int(since_hours))

    branch_proc = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else "unknown"

    status_proc = _run_git(root, ["status", "--porcelain"])
    dirty_files: list[dict[str, str]] = []
    if status_proc.returncode == 0:
        for line in status_proc.stdout.splitlines():
            if len(line) >= 4:
                dirty_files.append({"status": line[:2].strip() or "?", "path": line[3:].strip()})

    log_proc = _run_git(
        root,
        [
            "log",
            f"--since={hours} hours ago",
            "--pretty=format:%h%x1f%an%x1f%ar%x1f%s",
            "--no-merges",
        ],
    )
    commits: list[dict[str, str]] = []
    if log_proc.returncode == 0:
        for line in log_proc.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                commits.append(
                    {
                        "sha": parts[0],
                        "author": parts[1],
                        "when": parts[2],
                        "subject": parts[3],
                    }
                )

    wt_proc = _run_git(root, ["worktree", "list", "--porcelain"])
    worktrees = _parse_worktree_porcelain(wt_proc.stdout) if wt_proc.returncode == 0 else []

    # Collect recently changed files (from recent commits + dirty working tree)
    changed_paths: set[str] = {item["path"] for item in dirty_files}
    files_proc = _run_git(
        root,
        ["log", f"--since={hours} hours ago", "--name-only", "--pretty=format:"],
    )
    if files_proc.returncode == 0:
        for line in files_proc.stdout.splitlines():
            cleaned = line.strip()
            if cleaned:
                changed_paths.add(cleaned)

    todos: list[dict[str, Any]] = []
    for rel_path in sorted(changed_paths):
        full_path = root / rel_path
        if not full_path.is_file():
            continue
        try:
            text = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _TODO_PATTERN.search(line)
            if match:
                todos.append(
                    {
                        "kind": "todo_marker",
                        "tag": match.group(1),
                        "file": rel_path,
                        "line": lineno,
                        "location": f"{rel_path}:{lineno}",
                        "text": match.group(2).strip() or line.strip(),
                    }
                )

    findings: list[dict[str, Any]] = []
    for item in dirty_files:
        findings.append({"kind": "dirty_file", **item})
    for wt in worktrees:
        findings.append({"kind": "worktree", **wt})
    findings.extend(todos)

    metrics = {
        "branch": branch,
        "since_hours": hours,
        "recent_commits": len(commits),
        "dirty_files": len(dirty_files),
        "worktrees": len(worktrees),
        "todo_markers": len(todos),
    }

    md_lines = [
        f"# Morning Brief — `{root.name}` (`{branch}`)",
        "",
        f"- **Window:** last {hours}h",
        f"- **Recent commits:** {len(commits)}",
        f"- **Dirty files:** {len(dirty_files)}",
        f"- **Worktrees:** {len(worktrees)}",
        f"- **TODO/FIXME in recently changed files:** {len(todos)}",
        "",
        "## Recent Commits",
    ]
    if commits:
        for c in commits[:20]:
            md_lines.append(f"- `{c['sha']}` {c['subject']} ({c['author']}, {c['when']})")
    else:
        md_lines.append("- None in this window.")

    md_lines.append("")
    md_lines.append("## Dirty Files")
    if dirty_files:
        for d in dirty_files[:30]:
            md_lines.append(f"- `{d['status']}` `{d['path']}`")
    else:
        md_lines.append("- Working tree clean.")

    md_lines.append("")
    md_lines.append("## Worktrees")
    if worktrees:
        for wt in worktrees:
            wt_branch = wt.get("branch", "detached")
            md_lines.append(f"- `{wt.get('path', '')}` (`{wt_branch}`)")
    else:
        md_lines.append("- None detected.")

    md_lines.append("")
    md_lines.append("## Stale TODO / FIXME Markers")
    if todos:
        for t in todos[:30]:
            md_lines.append(f"- `{t['location']}` [{t['tag']}] {t['text']}")
    else:
        md_lines.append("- None in recently changed files.")

    summary = (
        f"Branch {branch}: {len(commits)} commits ({hours}h), "
        f"{len(dirty_files)} dirty files, {len(worktrees)} worktrees, {len(todos)} TODO/FIXME."
    )
    return _envelope(
        ok=branch_proc.returncode == 0,
        pack_id="dev-morning-brief",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines) + "\n",
        started_at=started,
    )


# ---------------------------------------------------------------------------
# 2. dev-diff-review
# ---------------------------------------------------------------------------


def _extract_python_symbols(source: str) -> list[str]:
    """Return sorted top-level and class-method symbol names from Python source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(node.name)
        elif isinstance(node, ast.ClassDef):
            symbols.append(node.name)
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(f"{node.name}.{child.name}")
    return symbols


def run_dev_diff_review(
    repo_root: str | Path = ".",
    base_ref: str = "HEAD",
    large_file_kb: int = 500,
) -> dict[str, Any]:
    """Review diff against base_ref: AST symbols, missing tests, large files, secrets."""
    started = time.perf_counter()
    root = Path(repo_root).resolve()
    size_threshold_bytes = max(1, int(large_file_kb)) * 1024

    diff_names_proc = _run_git(root, ["diff", "--name-only", base_ref])
    changed_files: set[str] = set()
    if diff_names_proc.returncode == 0:
        for line in diff_names_proc.stdout.splitlines():
            if line.strip():
                changed_files.add(line.strip())

    # Include untracked files
    untracked_proc = _run_git(root, ["ls-files", "--others", "--exclude-standard"])
    untracked_files: set[str] = set()
    if untracked_proc.returncode == 0:
        for line in untracked_proc.stdout.splitlines():
            if line.strip():
                untracked_files.add(line.strip())
                changed_files.add(line.strip())

    findings: list[dict[str, Any]] = []
    changed_symbols: list[dict[str, Any]] = []
    source_py_changed = False
    test_py_changed = False
    large_files_count = 0
    secret_hits_count = 0

    for rel_path in sorted(changed_files):
        full_path = root / rel_path
        norm = rel_path.replace("\\", "/")
        is_test = (
            norm.startswith("tests/")
            or "/tests/" in norm
            or Path(norm).name.startswith("test_")
            or Path(norm).name.endswith("_test.py")
        )

        # Large file check
        if full_path.is_file():
            try:
                size_bytes = full_path.stat().st_size
            except OSError:
                size_bytes = 0
            if size_bytes > size_threshold_bytes:
                large_files_count += 1
                findings.append(
                    {
                        "kind": "large_file",
                        "file": norm,
                        "size_kb": round(size_bytes / 1024.0, 2),
                        "threshold_kb": large_file_kb,
                    }
                )

        # Python AST symbol extraction
        if norm.endswith(".py") and full_path.is_file():
            if is_test:
                test_py_changed = True
            else:
                source_py_changed = True
            try:
                new_src = full_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                new_src = ""
            new_syms = set(_extract_python_symbols(new_src))
            old_proc = _run_git(root, ["show", f"{base_ref}:{norm}"])
            old_syms = (
                set(_extract_python_symbols(old_proc.stdout))
                if old_proc.returncode == 0
                else set()
            )
            added_or_present = sorted(new_syms - old_syms) if old_syms else sorted(new_syms)
            if not added_or_present and new_syms:
                added_or_present = sorted(new_syms)
            if added_or_present:
                entry = {
                    "kind": "changed_python_symbols",
                    "file": norm,
                    "symbols": added_or_present,
                }
                changed_symbols.append(entry)
                findings.append(entry)

    if source_py_changed and not test_py_changed:
        findings.append(
            {
                "kind": "missing_test_changes",
                "message": "Python source files changed without any test file updates.",
            }
        )

    # Scan added diff lines (tracked diff + untracked files) for secret patterns
    diff_proc = _run_git(root, ["diff", "--unified=0", base_ref])
    current_file = ""
    if diff_proc.returncode == 0:
        for line in diff_proc.stdout.splitlines():
            if line.startswith("+++ b/"):
                current_file = line[6:].strip()
                continue
            if line.startswith("+") and not line.startswith("+++"):
                added_text = line[1:]
                for pat_name, pat in _SECRET_PATTERNS:
                    if pat.search(added_text):
                        secret_hits_count += 1
                        findings.append(
                            {
                                "kind": "potential_secret",
                                "pattern": pat_name,
                                "file": current_file or "<diff>",
                            }
                        )

    for rel_path in sorted(untracked_files):
        full_path = root / rel_path
        if not full_path.is_file():
            continue
        try:
            content = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(content.splitlines(), start=1):
            for pat_name, pat in _SECRET_PATTERNS:
                if pat.search(line):
                    secret_hits_count += 1
                    findings.append(
                        {
                            "kind": "potential_secret",
                            "pattern": pat_name,
                            "file": rel_path.replace("\\", "/"),
                            "line": lineno,
                        }
                    )

    metrics = {
        "base_ref": base_ref,
        "changed_files": len(changed_files),
        "changed_symbol_files": len(changed_symbols),
        "missing_test_changes": bool(source_py_changed and not test_py_changed),
        "large_files": large_files_count,
        "potential_secrets": secret_hits_count,
    }

    md_lines = [
        f"# Diff Review — `{root.name}` (vs `{base_ref}`)",
        "",
        f"- **Changed/untracked files:** {len(changed_files)}",
        f"- **Python files with AST symbols:** {len(changed_symbols)}",
        f"- **Missing test changes:** {'YES' if metrics['missing_test_changes'] else 'no'}",
        f"- **Large files (> {large_file_kb} KB):** {large_files_count}",
        f"- **Potential secrets:** {secret_hits_count}",
        "",
        "## Findings",
    ]
    if findings:
        for f in findings:
            kind = f["kind"]
            if kind == "changed_python_symbols":
                md_lines.append(f"- **AST** `{f['file']}`: {', '.join(f['symbols'][:10])}")
            elif kind == "missing_test_changes":
                md_lines.append(f"- **Tests** {f['message']}")
            elif kind == "large_file":
                md_lines.append(
                    f"- **Large file** `{f['file']}` ({f['size_kb']} KB > {f['threshold_kb']} KB)"
                )
            elif kind == "potential_secret":
                md_lines.append(f"- **Secret ({f['pattern']})** in `{f['file']}`")
    else:
        md_lines.append("- No issues detected.")

    summary = (
        f"Diff vs {base_ref}: {len(changed_files)} files, {len(changed_symbols)} Python AST files, "
        f"{large_files_count} large files, {secret_hits_count} potential secrets."
    )
    return _envelope(
        ok=True,
        pack_id="dev-diff-review",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines) + "\n",
        started_at=started,
    )


# ---------------------------------------------------------------------------
# 3. dev-changelog-draft
# ---------------------------------------------------------------------------


def run_dev_changelog_draft(
    repo_root: str | Path = ".",
    since_ref: str | None = None,
) -> dict[str, Any]:
    """Group commits since latest tag (or since_ref) into Conventional Commit sections."""
    started = time.perf_counter()
    root = Path(repo_root).resolve()

    resolved_ref = since_ref
    if not resolved_ref:
        tag_proc = _run_git(root, ["describe", "--tags", "--abbrev=0"])
        if tag_proc.returncode == 0 and tag_proc.stdout.strip():
            resolved_ref = tag_proc.stdout.strip()
        else:
            resolved_ref = None

    rev_range = f"{resolved_ref}..HEAD" if resolved_ref else "HEAD"
    log_proc = _run_git(
        root,
        ["log", rev_range, "--pretty=format:%h%x1f%s", "--no-merges"],
    )

    sections: dict[str, list[dict[str, str]]] = {
        "Features": [],
        "Fixes": [],
        "Docs": [],
        "Chores": [],
        "Other": [],
    }
    findings: list[dict[str, Any]] = []

    if log_proc.returncode == 0:
        for line in log_proc.stdout.splitlines():
            parts = line.split("\x1f", 1)
            if len(parts) != 2:
                continue
            sha, subject = parts[0].strip(), parts[1].strip()
            match = _CONVENTIONAL_RE.match(subject)
            if match:
                ctype = match.group("type").lower()
                section = _SECTION_MAP.get(ctype, "Other")
                scope = match.group("scope") or ""
                desc = match.group("desc").strip()
            else:
                ctype = "other"
                section = "Other"
                scope = ""
                desc = subject
            item = {
                "sha": sha,
                "section": section,
                "type": ctype,
                "scope": scope,
                "description": desc,
                "subject": subject,
            }
            sections[section].append(item)
            findings.append({"kind": "commit", **item})

    total_commits = sum(len(items) for items in sections.values())
    range_label = f"{resolved_ref}..HEAD" if resolved_ref else "initial..HEAD"

    md_lines = [
        f"# Changelog Draft (`{range_label}`)",
        "",
    ]
    for sec_name in ("Features", "Fixes", "Docs", "Chores", "Other"):
        items = sections[sec_name]
        if not items:
            continue
        md_lines.append(f"## {sec_name}")
        for item in items:
            scope_prefix = f"**{item['scope']}:** " if item["scope"] else ""
            md_lines.append(f"- {scope_prefix}{item['description']} (`{item['sha']}`)")
        md_lines.append("")

    if total_commits == 0:
        md_lines.append("_No commits found in range._")
        md_lines.append("")

    metrics = {
        "since_ref": resolved_ref,
        "total_commits": total_commits,
        "counts_by_section": {k: len(v) for k, v in sections.items()},
    }
    summary = f"Changelog draft ({range_label}): {total_commits} commits grouped."
    return _envelope(
        ok=log_proc.returncode == 0,
        pack_id="dev-changelog-draft",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        started_at=started,
    )


# ---------------------------------------------------------------------------
# 4. dev-dead-code-sweep
# ---------------------------------------------------------------------------


def _extract_dunder_all(tree: ast.Module) -> set[str]:
    """Extract string names statically listed in `__all__`."""
    exported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "__all__" in targets and isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        exported.add(elt.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and isinstance(node.value, (ast.List, ast.Tuple, ast.Set))
        ):
            for elt in node.value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    exported.add(elt.value)
    return exported


def _collect_loaded_names(tree: ast.Module) -> set[str]:
    """Collect all Name identifiers loaded or referenced in annotations/expressions."""
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used.add(node.id)
    return used


def run_dev_dead_code_sweep(
    repo_root: str | Path = ".",
    target_dir: str = ".",
) -> dict[str, Any]:
    """Pure-Python AST scanner for unused imports and unreferenced private functions."""
    started = time.perf_counter()
    root = Path(repo_root).resolve()
    scan_root = (root / target_dir).resolve()

    findings: list[dict[str, Any]] = []
    files_scanned = 0
    unused_imports = 0
    unused_private_funcs = 0

    for dirpath, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            full_path = Path(dirpath) / filename
            try:
                rel_path = full_path.relative_to(root).as_posix()
            except ValueError:
                rel_path = full_path.as_posix()
            try:
                source = full_path.read_text(encoding="utf-8", errors="ignore")
                tree = ast.parse(source, filename=rel_path)
            except (OSError, SyntaxError):
                continue

            files_scanned += 1
            lines = source.splitlines()
            exported = _extract_dunder_all(tree)
            used_names = _collect_loaded_names(tree)

            # Check module-level imports
            for node in tree.body:
                if isinstance(node, ast.Import):
                    line_text = lines[node.lineno - 1] if node.lineno - 1 < len(lines) else ""
                    if "noqa" in line_text.lower():
                        continue
                    for alias in node.names:
                        bound = alias.asname or alias.name.split(".")[0]
                        if bound in exported or bound in used_names:
                            continue
                        unused_imports += 1
                        findings.append(
                            {
                                "kind": "unused_import",
                                "symbol": bound,
                                "file": rel_path,
                                "line": node.lineno,
                                "location": f"{rel_path}:{node.lineno}",
                            }
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.module == "__future__":
                        continue
                    line_text = lines[node.lineno - 1] if node.lineno - 1 < len(lines) else ""
                    if "noqa" in line_text.lower():
                        continue
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        bound = alias.asname or alias.name
                        if bound in exported or bound in used_names:
                            continue
                        unused_imports += 1
                        findings.append(
                            {
                                "kind": "unused_import",
                                "symbol": bound,
                                "file": rel_path,
                                "line": node.lineno,
                                "location": f"{rel_path}:{node.lineno}",
                            }
                        )
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = node.name
                    if name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
                        if name in exported or name in used_names:
                            continue
                        unused_private_funcs += 1
                        findings.append(
                            {
                                "kind": "unused_private_function",
                                "symbol": name,
                                "file": rel_path,
                                "line": node.lineno,
                                "location": f"{rel_path}:{node.lineno}",
                            }
                        )

    metrics = {
        "target_dir": target_dir,
        "files_scanned": files_scanned,
        "unused_imports": unused_imports,
        "unused_private_functions": unused_private_funcs,
        "total_findings": len(findings),
    }

    md_lines = [
        f"# Dead Code Sweep — `{root.name}/{target_dir}`",
        "",
        f"- **Python files scanned:** {files_scanned}",
        f"- **Unused imports:** {unused_imports}",
        f"- **Unused private functions:** {unused_private_funcs}",
        "",
        "## Findings",
    ]
    if findings:
        for f in findings:
            md_lines.append(f"- `{f['location']}` [{f['kind']}] `{f['symbol']}`")
    else:
        md_lines.append("- No dead code findings.")

    summary = (
        f"Scanned {files_scanned} Python files: {unused_imports} unused imports, "
        f"{unused_private_funcs} unused private functions."
    )
    return _envelope(
        ok=True,
        pack_id="dev-dead-code-sweep",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines) + "\n",
        started_at=started,
    )


# ---------------------------------------------------------------------------
# 5. dev-dependency-audit
# ---------------------------------------------------------------------------


def _is_unpinned_python_spec(spec: str) -> bool:
    cleaned = spec.strip()
    if not cleaned:
        return False
    if "*" in cleaned:
        return True
    return not any(op in cleaned for op in ("==", ">=", "<=", "~=", "!=", "<", ">", "@"))


def _parse_pyproject_toml(path: Path) -> tuple[list[str], str | None]:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    if tomllib is not None:
        try:
            data = tomllib.loads(raw)
        except (ValueError, tomllib.TOMLDecodeError):
            data = {}
        project = data.get("project", {}) if isinstance(data, dict) else {}
        deps = list(project.get("dependencies", []) or [])
        lic = project.get("license")
        license_str: str | None = None
        if isinstance(lic, str):
            license_str = lic
        elif isinstance(lic, dict):
            license_str = str(lic.get("text") or lic.get("file") or "") or None
        return [str(d) for d in deps], license_str

    # Python 3.10 regex fallback
    deps: list[str] = []
    dep_block = re.search(r"dependencies\s*=\s*\[(.*?)\]", raw, re.DOTALL)
    if dep_block:
        deps = re.findall(r'["\']([^"\']+)["\']', dep_block.group(1))
    lic_match = re.search(r'license\s*=\s*(?:\{\s*text\s*=\s*)?["\']([^"\']+)["\']', raw)
    return deps, lic_match.group(1) if lic_match else None


def run_dev_dependency_audit(repo_root: str | Path = ".") -> dict[str, Any]:
    """Inspect polyglot dependency manifests, unpinned specs, lockfiles, and licenses."""
    started = time.perf_counter()
    root = Path(repo_root).resolve()

    ecosystems: dict[str, dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []

    # 1. Python (pyproject.toml + requirements*.txt)
    py_manifests: list[str] = []
    py_deps: list[str] = []
    py_unpinned: list[str] = []
    py_license: str | None = None

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        py_manifests.append("pyproject.toml")
        deps, py_license = _parse_pyproject_toml(pyproject)
        py_deps.extend(deps)
        for dep in deps:
            if _is_unpinned_python_spec(dep):
                py_unpinned.append(dep)

    for req_file in sorted(root.glob("requirements*.txt")):
        if not req_file.is_file():
            continue
        py_manifests.append(req_file.name)
        for raw_line in req_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            py_deps.append(line)
            if _is_unpinned_python_spec(line):
                py_unpinned.append(line)

    if py_manifests:
        py_lockfiles = [name for name in ("uv.lock", "poetry.lock") if (root / name).is_file()]
        ecosystems["python"] = {
            "manifests": py_manifests,
            "dependency_count": len(py_deps),
            "unpinned": py_unpinned,
            "lockfiles": py_lockfiles,
            "has_lockfile": bool(py_lockfiles),
            "license": py_license,
        }
        findings.append({"kind": "ecosystem_audit", "ecosystem": "python", **ecosystems["python"]})

    # 2. Node.js (package.json)
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
        except json.JSONDecodeError:
            pkg = {}
        deps_map: dict[str, str] = {}
        for key in ("dependencies", "devDependencies"):
            val = pkg.get(key)
            if isinstance(val, dict):
                deps_map.update({str(k): str(v) for k, v in val.items()})
        node_unpinned = [
            f"{k}@{v}" for k, v in deps_map.items() if v.strip() in ("*", "latest", "")
        ]
        node_lockfiles = [
            name
            for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
            if (root / name).is_file()
        ]
        node_license = pkg.get("license") if isinstance(pkg.get("license"), str) else None
        ecosystems["node"] = {
            "manifests": ["package.json"],
            "dependency_count": len(deps_map),
            "unpinned": node_unpinned,
            "lockfiles": node_lockfiles,
            "has_lockfile": bool(node_lockfiles),
            "license": node_license,
        }
        findings.append({"kind": "ecosystem_audit", "ecosystem": "node", **ecosystems["node"]})

    # 3. Rust (Cargo.toml)
    cargo_toml = root / "Cargo.toml"
    if cargo_toml.is_file():
        raw = cargo_toml.read_text(encoding="utf-8", errors="ignore")
        cargo_deps: dict[str, str] = {}
        cargo_license: str | None = None
        if tomllib is not None:
            try:
                data = tomllib.loads(raw)
            except (ValueError, tomllib.TOMLDecodeError):
                data = {}
            pkg_tbl = data.get("package", {}) if isinstance(data, dict) else {}
            if isinstance(pkg_tbl, dict) and isinstance(pkg_tbl.get("license"), str):
                cargo_license = pkg_tbl["license"]
            for sec in ("dependencies", "dev-dependencies"):
                tbl = data.get(sec, {}) if isinstance(data, dict) else {}
                if isinstance(tbl, dict):
                    for k, v in tbl.items():
                        if isinstance(v, str):
                            cargo_deps[k] = v
                        elif isinstance(v, dict):
                            cargo_deps[k] = str(v.get("version", "*"))
        else:
            lic_m = re.search(r'license\s*=\s*"([^"]+)"', raw)
            cargo_license = lic_m.group(1) if lic_m else None
            in_deps = False
            for line in raw.splitlines():
                stripped = line.strip()
                if stripped.startswith("["):
                    in_deps = stripped in ("[dependencies]", "[dev-dependencies]")
                    continue
                if in_deps and "=" in stripped and not stripped.startswith("#"):
                    k, v = stripped.split("=", 1)
                    cargo_deps[k.strip()] = v.strip().strip('"')
        rust_unpinned = [f"{k}={v}" for k, v in cargo_deps.items() if "*" in v or not v]
        rust_lockfiles = ["Cargo.lock"] if (root / "Cargo.lock").is_file() else []
        ecosystems["rust"] = {
            "manifests": ["Cargo.toml"],
            "dependency_count": len(cargo_deps),
            "unpinned": rust_unpinned,
            "lockfiles": rust_lockfiles,
            "has_lockfile": bool(rust_lockfiles),
            "license": cargo_license,
        }
        findings.append({"kind": "ecosystem_audit", "ecosystem": "rust", **ecosystems["rust"]})

    # 4. Go (go.mod)
    go_mod = root / "go.mod"
    if go_mod.is_file():
        raw = go_mod.read_text(encoding="utf-8", errors="ignore")
        go_deps: list[str] = []
        in_require = False
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("require ("):
                in_require = True
                continue
            if in_require and stripped == ")":
                in_require = False
                continue
            if in_require and stripped and not stripped.startswith("//"):
                go_deps.append(stripped.split()[0])
            elif stripped.startswith("require ") and "(" not in stripped:
                parts = stripped.split()
                if len(parts) >= 2:
                    go_deps.append(parts[1])
        go_lockfiles = ["go.sum"] if (root / "go.sum").is_file() else []
        ecosystems["go"] = {
            "manifests": ["go.mod"],
            "dependency_count": len(go_deps),
            "unpinned": [],
            "lockfiles": go_lockfiles,
            "has_lockfile": bool(go_lockfiles),
            "license": None,
        }
        findings.append({"kind": "ecosystem_audit", "ecosystem": "go", **ecosystems["go"]})

    total_deps = sum(e["dependency_count"] for e in ecosystems.values())
    total_unpinned = sum(len(e["unpinned"]) for e in ecosystems.values())

    metrics = {
        "ecosystems_detected": sorted(ecosystems.keys()),
        "total_dependencies": total_deps,
        "total_unpinned": total_unpinned,
        "ecosystems": ecosystems,
    }

    md_lines = [
        f"# Dependency Audit — `{root.name}`",
        "",
        f"- **Ecosystems detected:** {', '.join(metrics['ecosystems_detected']) or 'none'}",
        f"- **Total dependencies:** {total_deps}",
        f"- **Unpinned/wildcard specs:** {total_unpinned}",
        "",
    ]
    for eco_name, info in ecosystems.items():
        md_lines.append(f"## {eco_name.title()}")
        md_lines.append(f"- **Manifests:** {', '.join(info['manifests'])}")
        md_lines.append(f"- **Dependencies:** {info['dependency_count']}")
        md_lines.append(f"- **Unpinned:** {len(info['unpinned'])}")
        md_lines.append(
            f"- **Lockfiles:** {', '.join(info['lockfiles']) if info['lockfiles'] else 'missing'}"
        )
        md_lines.append(f"- **License:** {info['license'] or 'unspecified'}")
        md_lines.append("")

    summary = (
        f"Audited {len(ecosystems)} ecosystems: {total_deps} dependencies, "
        f"{total_unpinned} unpinned specs."
    )
    return _envelope(
        ok=True,
        pack_id="dev-dependency-audit",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        started_at=started,
    )


# ---------------------------------------------------------------------------
# 6. dev-worktree-sweep
# ---------------------------------------------------------------------------


def _detect_base_branch(repo_root: Path, base_branch: str | None) -> str:
    if base_branch:
        return base_branch
    for candidate in ("main", "master"):
        check = _run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{candidate}"])
        if check.returncode == 0:
            return candidate
    head_proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    return head_proc.stdout.strip() if head_proc.returncode == 0 else "HEAD"


def run_dev_worktree_sweep(
    repo_root: str | Path = ".",
    dry_run: bool = True,
    apply: bool = False,
    base_branch: str | None = None,
) -> dict[str, Any]:
    """Inspect linked worktrees; remove only clean, merged, non-primary ones when apply=True."""
    started = time.perf_counter()
    root = Path(repo_root).resolve()
    effective_apply = bool(apply)
    effective_dry_run = False if effective_apply else bool(dry_run)

    resolved_base = _detect_base_branch(root, base_branch)

    wt_proc = _run_git(root, ["worktree", "list", "--porcelain"])
    worktrees = _parse_worktree_porcelain(wt_proc.stdout) if wt_proc.returncode == 0 else []

    merged_proc = _run_git(root, ["branch", "--merged", resolved_base])
    merged_branches: set[str] = set()
    if merged_proc.returncode == 0:
        for line in merged_proc.stdout.splitlines():
            name = line.lstrip("*+ ").strip()
            if name:
                merged_branches.add(name)

    findings: list[dict[str, Any]] = []
    candidates: list[str] = []
    removed: list[str] = []
    preserved: list[str] = []

    for idx, wt in enumerate(worktrees):
        wt_path_str = wt.get("path", "")
        wt_path = Path(wt_path_str).resolve() if wt_path_str else root
        branch = wt.get("branch")
        is_primary = idx == 0

        # Check cleanliness of this worktree
        st_proc = _run_git(wt_path, ["status", "--porcelain"])
        is_clean = st_proc.returncode == 0 and not st_proc.stdout.strip()
        is_merged = bool(branch and branch in merged_branches and branch != resolved_base)

        eligible = (not is_primary) and is_clean and is_merged and not wt.get("locked", False)
        action = "preserve"
        reason = "primary_worktree" if is_primary else ""
        if not is_primary:
            if not is_clean:
                reason = "dirty"
            elif not is_merged:
                reason = "unmerged"
            elif wt.get("locked", False):
                reason = "locked"
            else:
                reason = "clean_and_merged"
                candidates.append(str(wt_path))
                if effective_apply:
                    rm_proc = _run_git(root, ["worktree", "remove", str(wt_path)])
                    if rm_proc.returncode == 0:
                        action = "removed"
                        removed.append(str(wt_path))
                    else:
                        action = "remove_failed"
                        reason = rm_proc.stderr.strip() or "git_worktree_remove_failed"
                        preserved.append(str(wt_path))
                else:
                    action = "would_remove"
                    preserved.append(str(wt_path))
        else:
            preserved.append(str(wt_path))

        findings.append(
            {
                "kind": "worktree",
                "path": str(wt_path),
                "branch": branch,
                "is_primary": is_primary,
                "is_clean": is_clean,
                "is_merged": is_merged,
                "eligible": eligible,
                "action": action,
                "reason": reason,
            }
        )

    metrics = {
        "base_branch": resolved_base,
        "dry_run": effective_dry_run,
        "apply": effective_apply,
        "total_worktrees": len(worktrees),
        "eligible_candidates": len(candidates),
        "removed_count": len(removed),
        "preserved_count": len(preserved),
        "merged_branches": sorted(merged_branches),
    }

    md_lines = [
        f"# Worktree Sweep — `{root.name}` (base: `{resolved_base}`)",
        "",
        f"- **Mode:** {'APPLY' if effective_apply else 'DRY-RUN'}",
        f"- **Total worktrees:** {len(worktrees)}",
        f"- **Eligible clean+merged candidates:** {len(candidates)}",
        f"- **Removed:** {len(removed)}",
        "",
        "## Worktrees",
    ]
    for f in findings:
        md_lines.append(
            f"- `{f['path']}` (`{f['branch'] or 'detached'}`) — **{f['action']}** ({f['reason']})"
        )

    summary = (
        f"Worktree sweep ({'apply' if effective_apply else 'dry-run'}): "
        f"{len(candidates)} eligible, {len(removed)} removed, {len(preserved)} preserved."
    )
    return _envelope(
        ok=wt_proc.returncode == 0,
        pack_id="dev-worktree-sweep",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines) + "\n",
        started_at=started,
    )


# ---------------------------------------------------------------------------
# Registry & CLI
# ---------------------------------------------------------------------------

PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "dev-morning-brief": run_dev_morning_brief,
    "dev-diff-review": run_dev_diff_review,
    "dev-changelog-draft": run_dev_changelog_draft,
    "dev-dead-code-sweep": run_dev_dead_code_sweep,
    "dev-dependency-audit": run_dev_dependency_audit,
    "dev-worktree-sweep": run_dev_worktree_sweep,
}


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python -m fractalpus.smartscripts.library.dev_packs`."""
    parser = argparse.ArgumentParser(
        prog="dev_packs",
        description="Run Developer Daily-Drivers SmartScripts (`dev/*`).",
    )
    parser.add_argument("pack_id", choices=sorted(PACK_HANDLERS.keys()))
    parser.add_argument("--repo-root", default=".", help="Repository root path.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    parser.add_argument("--since-hours", type=int, default=24)
    parser.add_argument("--base-ref", default="HEAD")
    parser.add_argument("--large-file-kb", type=int, default=500)
    parser.add_argument("--since-ref", default=None)
    parser.add_argument("--target-dir", default=".")
    parser.add_argument("--base-branch", default=None)
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--dry-run", action="store_true", default=True)

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.pack_id == "dev-morning-brief":
        result = run_dev_morning_brief(repo_root=args.repo_root, since_hours=args.since_hours)
    elif args.pack_id == "dev-diff-review":
        result = run_dev_diff_review(
            repo_root=args.repo_root,
            base_ref=args.base_ref,
            large_file_kb=args.large_file_kb,
        )
    elif args.pack_id == "dev-changelog-draft":
        result = run_dev_changelog_draft(repo_root=args.repo_root, since_ref=args.since_ref)
    elif args.pack_id == "dev-dead-code-sweep":
        result = run_dev_dead_code_sweep(repo_root=args.repo_root, target_dir=args.target_dir)
    elif args.pack_id == "dev-dependency-audit":
        result = run_dev_dependency_audit(repo_root=args.repo_root)
    elif args.pack_id == "dev-worktree-sweep":
        result = run_dev_worktree_sweep(
            repo_root=args.repo_root,
            dry_run=args.dry_run,
            apply=args.apply,
            base_branch=args.base_branch,
        )
    else:  # pragma: no cover
        return 2

    if args.as_json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        sys.stdout.write(result["markdown"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
