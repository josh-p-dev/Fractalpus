"""Git history archaeology and TODO comment harvesting for exorcist."""

from __future__ import annotations

from collections.abc import Sequence
import difflib
import io
import os
from pathlib import Path
import subprocess
import tokenize
from typing import Any

from .harvester_docs import _read_bounded_text
from .models import (
    GitArchaeology,
    GitCommitFact,
    _CODE_EXTENSIONS,
    _TODO_TAG_RE,
    _facade_attr,
    emit_exorcist_decision_effect,
)


def _run_git(
    repo_root: Path, args: Sequence[str], *, timeout: int = 15
) -> tuple[bool, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode == 0, proc.stdout, proc.stderr.strip()


def _parse_git_log_records(raw: str) -> tuple[dict[str, Any], ...]:
    commits: list[dict[str, Any]] = []
    for record in raw.split("\x1e"):
        cleaned = record.strip("\r\n")
        if not cleaned:
            continue
        parts = cleaned.split("\x1f")
        if len(parts) < 4:
            continue
        fact = GitCommitFact(
            sha=parts[0].strip(),
            date_iso=parts[1].strip(),
            subject=parts[2].strip(),
            body=parts[3].strip(),
        )
        commits.append(fact.to_dict())
    return tuple(commits)


def _find_current_readme_path(
    repo_root: Path, files: Sequence[tuple[Path, str]]
) -> tuple[Path | None, str | None]:
    candidates: list[tuple[int, str, Path]] = []
    order = {"readme.md": 0, "readme.rst": 1, "readme.txt": 2}
    for fpath, rel in files:
        if "/" in rel:
            continue
        lower = rel.lower()
        if lower in order:
            candidates.append((order[lower], rel, fpath))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2], candidates[0][1]


_DOC_TEXT_EXTENSIONS: frozenset[str] = frozenset({".md", ".rst", ".txt"})


def _harvest_todo_comments(
    files: Sequence[tuple[Path, str]], *, max_doc_chars: int
) -> tuple[dict[str, Any], ...]:
    hits: list[dict[str, Any]] = []
    for fpath, rel in files:
        suffix = fpath.suffix.lower()
        if suffix not in _CODE_EXTENSIONS or suffix in _DOC_TEXT_EXTENSIONS:
            continue
        try:
            raw_bytes = fpath.read_bytes()
        except OSError:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        if max_doc_chars > 0 and len(text) > max_doc_chars:
            text = text[:max_doc_chars]
        if suffix == ".py":
            if not _TODO_TAG_RE.search(text):
                continue
            try:
                for tok_type, tok_str, (start_line, _), _, _ in tokenize.generate_tokens(
                    io.StringIO(text).readline
                ):
                    if tok_type != tokenize.COMMENT:
                        continue
                    m = _TODO_TAG_RE.search(tok_str)
                    if m:
                        hits.append(
                            {
                                "path": rel,
                                "line": start_line,
                                "tag": m.group(1),
                                "text": tok_str.strip(),
                            }
                        )
            except (tokenize.TokenError, IndentationError):
                pass
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            m = _TODO_TAG_RE.search(line)
            if m:
                hits.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "tag": m.group(1),
                        "text": line.strip(),
                    }
                )
    return tuple(hits)


def _harvest_git_archaeology(
    repo_root: Path,
    files: Sequence[tuple[Path, str]],
    *,
    max_doc_chars: int,
) -> GitArchaeology:
    run_git = _facade_attr("_run_git", _run_git)
    errors: list[str] = []
    readme_path, readme_rel = _find_current_readme_path(repo_root, files)
    readme_current: str | None = None
    if readme_path is not None:
        try:
            readme_current, _b, _s, _t, _o = _read_bounded_text(
                readme_path, max_chars=max_doc_chars
            )
        except OSError as exc:
            errors.append(f"readme_read_error: {type(exc).__name__}")

    todo_comments = _harvest_todo_comments(files, max_doc_chars=max_doc_chars)

    ok_top, top_out, _top_err = run_git(repo_root, ["rev-parse", "--show-toplevel"])
    is_git_repo = False
    if ok_top and top_out.strip():
        try:
            top_norm = os.path.normcase(
                os.path.normpath(str(Path(top_out.strip()).resolve()))
            )
            root_norm = os.path.normcase(os.path.normpath(str(repo_root.resolve())))
            is_git_repo = top_norm == root_norm
        except OSError:
            is_git_repo = False

    if not is_git_repo:
        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.harvester_git",
            action="harvest_git_archaeology",
            consumer_id="exorcist.evidence_packet_consumer",
            activation_mechanism=(
                "fractalpus.exorcist_cells.harvester_git:_harvest_git_archaeology"
            ),
            before=f"repo:{repo_root.name}:git_archaeology=unharvested",
            after=f"repo:{repo_root.name}:is_git_repo=False,todos={len(todo_comments)}",
            receipt_id=f"git_archaeology:{repo_root.name}:non_git",
            effective=False,
            detail={
                "is_git_repo": False,
                "todo_count": len(todo_comments),
                "error_count": len(errors),
            },
        )
        return GitArchaeology(
            is_git_repo=False,
            earliest_commits=(),
            recent_commits=(),
            readme_origin_snapshot=None,
            readme_current_snapshot=readme_current,
            readme_diff_excerpt="",
            abandoned_branches=(),
            todo_comments=todo_comments,
            errors=tuple(errors),
        )

    fmt = "%H%x1f%aI%x1f%s%x1f%b%x1e"
    ok_early, early_out, early_err = run_git(
        repo_root, ["rev-list", "--reverse", "HEAD"]
    )
    earliest_commits: tuple[dict[str, Any], ...] = ()
    if ok_early:
        first_shas = [s.strip() for s in early_out.splitlines() if s.strip()][:5]
        if first_shas:
            ok_show_early, show_early_out, show_early_err = run_git(
                repo_root,
                ["show", "--no-patch", f"--format={fmt}", *first_shas],
            )
            if ok_show_early:
                earliest_commits = _parse_git_log_records(show_early_out)
            elif show_early_err:
                errors.append(f"git_earliest_log: {show_early_err}")
    elif early_err:
        errors.append(f"git_earliest_log: {early_err}")

    ok_recent, recent_out, recent_err = run_git(
        repo_root, ["log", "--max-count=10", f"--format={fmt}"]
    )
    recent_commits = _parse_git_log_records(recent_out) if ok_recent else ()
    if not ok_recent and recent_err:
        errors.append(f"git_recent_log: {recent_err}")

    readme_origin: str | None = None
    target_readme_rel = readme_rel or "README.md"
    ok_rlog, rlog_out, rlog_err = run_git(
        repo_root,
        ["log", "--reverse", "--format=%H", "--", target_readme_rel],
    )
    if ok_rlog and rlog_out.strip():
        first_sha = rlog_out.splitlines()[0].strip()
        ok_show, show_out, show_err = run_git(
            repo_root, ["show", f"{first_sha}:{target_readme_rel}"]
        )
        if ok_show:
            readme_origin = (
                show_out[:max_doc_chars]
                if max_doc_chars > 0 and len(show_out) > max_doc_chars
                else show_out
            )
        elif show_err:
            errors.append(f"git_readme_origin_show: {show_err}")
    elif not ok_rlog and rlog_err:
        errors.append(f"git_readme_log: {rlog_err}")

    readme_diff = ""
    if (
        readme_origin is not None
        and readme_current is not None
        and readme_origin != readme_current
    ):
        diff_lines = list(
            difflib.unified_diff(
                readme_origin.splitlines(keepends=True),
                readme_current.splitlines(keepends=True),
                fromfile=f"origin/{target_readme_rel}",
                tofile=f"current/{target_readme_rel}",
            )
        )
        readme_diff = "".join(diff_lines)
        if max_doc_chars > 0 and len(readme_diff) > max_doc_chars:
            readme_diff = readme_diff[:max_doc_chars]

    ok_cur_br, cur_br_out, _cur_br_err = run_git(
        repo_root, ["branch", "--show-current"]
    )
    current_branch = cur_br_out.strip() if ok_cur_br else ""
    ok_refs, refs_out, refs_err = run_git(
        repo_root, ["for-each-ref", "--format=%(refname:short)", "refs/heads"]
    )
    abandoned: list[str] = []
    if ok_refs:
        for line in refs_out.splitlines():
            bname = line.strip()
            if bname and bname != current_branch:
                abandoned.append(bname)
    elif refs_err:
        errors.append(f"git_branches: {refs_err}")

    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.harvester_git",
        action="harvest_git_archaeology",
        consumer_id="exorcist.evidence_packet_consumer",
        activation_mechanism=(
            "fractalpus.exorcist_cells.harvester_git:_harvest_git_archaeology"
        ),
        before=f"repo:{repo_root.name}:git_archaeology=unharvested",
        after=(
            f"repo:{repo_root.name}:is_git_repo=True,"
            f"earliest={len(earliest_commits)},recent={len(recent_commits)},"
            f"branches={len(abandoned)},todos={len(todo_comments)}"
        ),
        receipt_id=(
            f"git_archaeology:{repo_root.name}:"
            f"earliest={len(earliest_commits)}:recent={len(recent_commits)}"
        ),
        effective=True,
        detail={
            "is_git_repo": True,
            "earliest_count": len(earliest_commits),
            "recent_count": len(recent_commits),
            "abandoned_branch_count": len(abandoned),
            "todo_count": len(todo_comments),
            "error_count": len(errors),
        },
    )
    return GitArchaeology(
        is_git_repo=True,
        earliest_commits=earliest_commits,
        recent_commits=recent_commits,
        readme_origin_snapshot=readme_origin,
        readme_current_snapshot=readme_current,
        readme_diff_excerpt=readme_diff,
        abandoned_branches=tuple(abandoned),
        todo_comments=todo_comments,
        errors=tuple(errors),
    )
