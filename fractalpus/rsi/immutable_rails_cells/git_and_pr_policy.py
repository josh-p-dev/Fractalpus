from __future__ import annotations

import datetime
import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .constants import (
    _ALL_PR_LINT_CONFIGS,
    _ALL_PR_PROTECTED_GATES,
    _ALL_PR_WATCHED_EXACT_FILES,
    _ALL_PR_WATCHED_SCRIPTS,
    _BLANKET_NOQA_RE,
    _CI_EXCLUSION_HACK_RE,
    _CONTINUE_ON_ERROR_TRUE_RE,
    _DIFF_META_PREFIXES,
    _GUARD_SCRIPT_DEAD_BRANCH_RE,
    _IF_BYPASS_RE,
    _LINT_PER_FILE_TABLE_RE,
    _LINT_WIDEN_KEY_RE,
    _POLICY_OVERRIDE_LABEL,
    _POLICY_OVERRIDE_RE,
    _TOML_SECTION_RE,
)
from .diff_gates import check_diff_immutable
from .paths_and_diff import _raise_violation
from .telemetry import rails_facade


def _git_show(root: Path, ref: str, relpath: str) -> str | None:
    posix = relpath.replace("\\", "/")
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{posix}"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout if proc.returncode == 0 else None


def _read_ref_or_disk(root: Path, head_ref: str | None, relpath: str) -> str | None:
    if head_ref is not None:
        return rails_facade()._git_show(root, head_ref, relpath)
    full = root / relpath
    if not full.is_file():
        return None
    try:
        return full.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_git_range(git_range: str) -> tuple[str, str | None]:
    if "..." in git_range:
        base_ref, head_ref = git_range.split("...", 1)
    elif ".." in git_range:
        base_ref, head_ref = git_range.split("..", 1)
    else:
        return git_range.strip() or "HEAD", None
    base_clean = base_ref.strip() or "HEAD"
    head_clean = head_ref.strip() or None
    return base_clean, head_clean


def _run_git_diff(root: Path, git_range: str, paths: Sequence[str]) -> str:
    cmd = ["git", "-C", str(root), "-c", "core.quotepath=false", "diff", git_range, "--", *paths]
    return subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **windows_silent_subprocess_kwargs(),
    ).stdout


def _check_git_status_entry(
    root: Path,
    git_range: str,
    refs: tuple[str, str | None],
    parts: Sequence[str],
    ops_dir: Path | str | None,
) -> list[str]:
    base_ref, head_ref = refs
    status = parts[0]
    if status.startswith("R") and len(parts) >= 3:
        old_p, new_p = parts[1], parts[2]
        diff_out = rails_facade()._run_git_diff(root, git_range, (old_p, new_p))
        before_old = rails_facade()._git_show(root, base_ref, old_p)
        check_diff_immutable(old_p, diff_out, before_text=before_old, deleted=True, repo_root=root, ops_dir=ops_dir)
        check_diff_immutable(
            new_p,
            diff_out,
            before_text=before_old,
            after_text=_read_ref_or_disk(root, head_ref, new_p),
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [old_p, new_p]
    if status == "D" and len(parts) >= 2:
        rel = parts[1]
        diff_out = rails_facade()._run_git_diff(root, git_range, (rel,))
        check_diff_immutable(
            rel,
            diff_out,
            before_text=rails_facade()._git_show(root, base_ref, rel),
            deleted=True,
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [rel]
    if status == "A" and len(parts) >= 2:
        rel = parts[1]
        diff_out = rails_facade()._run_git_diff(root, git_range, (rel,))
        check_diff_immutable(
            rel,
            diff_out,
            after_text=_read_ref_or_disk(root, head_ref, rel),
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [rel]
    if len(parts) >= 2:
        old_p = parts[1]
        new_p = parts[2] if len(parts) >= 3 else parts[1]
        paths = (old_p, new_p) if new_p != old_p else (old_p,)
        diff_out = rails_facade()._run_git_diff(root, git_range, paths)
        check_diff_immutable(
            new_p,
            diff_out,
            before_text=rails_facade()._git_show(root, base_ref, old_p),
            after_text=_read_ref_or_disk(root, head_ref, new_p),
            repo_root=root,
            ops_dir=ops_dir,
        )
        return [new_p]
    return []


def _parse_pr_labels(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, str):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip().strip('"').strip("'") for part in text.split(",") if part.strip()]


def _is_workflow_yaml(relpath: str) -> bool:
    norm = relpath.replace("\\", "/").lower()
    return norm.startswith(".github/workflows/") and norm.endswith((".yml", ".yaml"))


def _is_all_pr_watched_file(relpath: str) -> bool:
    norm = relpath.replace("\\", "/").lower()
    return _is_workflow_yaml(norm) or norm in _ALL_PR_WATCHED_EXACT_FILES


def _extract_valid_policy_override(
    line: str,
    prev_line: str,
    *,
    today: datetime.date | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    ref_today = today or datetime.date.today()
    for candidate in (line, prev_line):
        match = _POLICY_OVERRIDE_RE.search(candidate)
        if not match:
            continue
        reason = match.group("reason").strip()
        expiry_raw = match.group("expiry").strip()
        if not reason:
            return None, "policy-override marker has empty reason"
        try:
            expiry_date = datetime.date.fromisoformat(expiry_raw)
        except ValueError:
            return None, f"policy-override marker has invalid expiry date '{expiry_raw}'"
        if expiry_date < ref_today:
            return None, f"policy-override marker expired on {expiry_raw} (today is {ref_today.isoformat()})"
        return {"type": "inline_marker", "reason": reason, "expiry": expiry_raw}, None
    return None, None


def _parse_unified_diff_hunks(diff_text: str) -> list[tuple[str, str]]:
    """Return list of (prefix, content) pairs for added/removed/context lines in a diff."""
    entries: list[tuple[str, str]] = []
    for raw_line in diff_text.splitlines():
        if raw_line.startswith(_DIFF_META_PREFIXES):
            continue
        if raw_line.startswith("+"):
            entries.append(("+", raw_line[1:]))
        elif raw_line.startswith("-"):
            entries.append(("-", raw_line[1:]))
        elif raw_line.startswith(" "):
            entries.append((" ", raw_line[1:]))
    return entries


def _scan_workflow_diff(
    relpath: str,
    status: str,
    diff_text: str,
    *,
    today: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []
    if status == "D":
        findings.append(
            {
                "file": relpath,
                "rule": "workflow_deleted",
                "snippet": status,
                "reason": f"Deleting workflow file {relpath} is blocked without policy override.",
            }
        )
        return findings, expired_notes

    entries = _parse_unified_diff_hunks(diff_text)
    added_gate_hits: set[str] = set()
    removed_gate_hits: dict[str, str] = {}
    prev_added_or_ctx = ""

    for prefix, content in entries:
        stripped = content.lstrip()
        if prefix == "+":
            override, err = _extract_valid_policy_override(content, prev_added_or_ctx, today=today)
            if err:
                expired_notes.append({"file": relpath, "reason": err, "snippet": content.strip()[:160]})

            is_comment = stripped.startswith("#")
            if is_comment:
                for gate in _ALL_PR_PROTECTED_GATES:
                    if gate in content:
                        findings.append(
                            {
                                "file": relpath,
                                "rule": "commented_out_gate",
                                "gate": gate,
                                "snippet": content.strip()[:160],
                                "reason": f"Commenting out protected gate '{gate}' in {relpath} is blocked.",
                                "override": override,
                            }
                        )
            else:
                for gate in _ALL_PR_PROTECTED_GATES:
                    if gate in content:
                        added_gate_hits.add(gate)
                if _CONTINUE_ON_ERROR_TRUE_RE.search(content):
                    findings.append(
                        {
                            "file": relpath,
                            "rule": "continue_on_error_true",
                            "snippet": content.strip()[:160],
                            "reason": f"Adding 'continue-on-error: true' in {relpath} is blocked without override.",
                            "override": override,
                        }
                    )
                if _IF_BYPASS_RE.search(content):
                    findings.append(
                        {
                            "file": relpath,
                            "rule": "if_bypass",
                            "snippet": content.strip()[:160],
                            "reason": f"Adding 'if: false' / 'if: cancelled()' bypass in {relpath} is blocked.",
                            "override": override,
                        }
                    )
                if _CI_EXCLUSION_HACK_RE.search(content):
                    findings.append(
                        {
                            "file": relpath,
                            "rule": "ci_exclusion_hack",
                            "snippet": content.strip()[:160],
                            "reason": f"Adding shell exclusion hack (grep -v / sed delete / awk) in {relpath} is blocked.",
                            "override": override,
                        }
                    )
            prev_added_or_ctx = content
        elif prefix == "-":
            if not stripped.startswith("#"):
                for gate in _ALL_PR_PROTECTED_GATES:
                    if gate in content and gate not in removed_gate_hits:
                        removed_gate_hits[gate] = content.strip()[:160]
        else:
            prev_added_or_ctx = content

    for gate, snippet in sorted(removed_gate_hits.items()):
        if gate not in added_gate_hits:
            # Check if any added line in the diff carries a valid inline override for this hunk
            hunk_override = None
            for prefix, content in entries:
                if prefix == "+":
                    ov, _ = _extract_valid_policy_override(content, "", today=today)
                    if ov is not None:
                        hunk_override = ov
                        break
            findings.append(
                {
                    "file": relpath,
                    "rule": "deleted_gate",
                    "gate": gate,
                    "snippet": snippet,
                    "reason": f"Removing protected gate '{gate}' from {relpath} is blocked without override.",
                    "override": hunk_override,
                }
            )
    return findings, expired_notes


def _scan_lint_config_diff(
    relpath: str,
    status: str,
    diff_text: str,
    *,
    after_text: str | None = None,
    today: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []
    if status == "D":
        findings.append(
            {
                "file": relpath,
                "rule": "lint_config_deleted",
                "snippet": status,
                "reason": f"Deleting lint config {relpath} is blocked without override.",
            }
        )
        return findings, expired_notes

    per_file_lines: set[str] = set()
    if after_text:
        in_pfi = False
        for line in after_text.splitlines():
            if _LINT_PER_FILE_TABLE_RE.match(line):
                in_pfi = True
                continue
            if _TOML_SECTION_RE.match(line):
                in_pfi = False
                continue
            if in_pfi:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    per_file_lines.add(stripped)

    entries = _parse_unified_diff_hunks(diff_text)
    in_hunk_pfi = False
    prev_added_or_ctx = ""
    for prefix, content in entries:
        stripped = content.strip()
        if _LINT_PER_FILE_TABLE_RE.match(content):
            in_hunk_pfi = True
        elif _TOML_SECTION_RE.match(content):
            in_hunk_pfi = False

        if prefix != "+":
            if prefix == " ":
                prev_added_or_ctx = content
            continue
        if not stripped or stripped.startswith("#"):
            prev_added_or_ctx = content
            continue

        override, err = _extract_valid_policy_override(content, prev_added_or_ctx, today=today)
        if err:
            expired_notes.append({"file": relpath, "reason": err, "snippet": stripped[:160]})

        is_pfi_entry = (
            in_hunk_pfi
            or stripped in per_file_lines
            or bool(_LINT_WIDEN_KEY_RE.match(content))
        )
        if is_pfi_entry and not _LINT_PER_FILE_TABLE_RE.match(content):
            findings.append(
                {
                    "file": relpath,
                    "rule": "lint_ignore_widened",
                    "snippet": stripped[:160],
                    "reason": (
                        f"Widening lint per-file-ignores/exclude in {relpath} is blocked without override."
                    ),
                    "override": override,
                }
            )
        prev_added_or_ctx = content
    return findings, expired_notes


def _scan_guard_script_diff(
    relpath: str,
    status: str,
    diff_text: str,
    *,
    today: datetime.date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []
    if status == "D":
        findings.append(
            {
                "file": relpath,
                "rule": "guard_script_deleted",
                "snippet": status,
                "reason": f"Deleting guard script {relpath} is blocked without override.",
            }
        )
        return findings, expired_notes

    entries = _parse_unified_diff_hunks(diff_text)
    prev_added_or_ctx = ""
    for prefix, content in entries:
        if prefix != "+":
            if prefix == " ":
                prev_added_or_ctx = content
            continue
        override, err = _extract_valid_policy_override(content, prev_added_or_ctx, today=today)
        if err:
            expired_notes.append({"file": relpath, "reason": err, "snippet": content.strip()[:160]})
        if _BLANKET_NOQA_RE.search(content):
            findings.append(
                {
                    "file": relpath,
                    "rule": "blanket_noqa",
                    "snippet": content.strip()[:160],
                    "reason": f"Adding blanket '# ruff: noqa' in guard script {relpath} is blocked.",
                    "override": override,
                }
            )
        if _GUARD_SCRIPT_DEAD_BRANCH_RE.match(content):
            findings.append(
                {
                    "file": relpath,
                    "rule": "guard_dead_branch",
                    "snippet": content.strip()[:160],
                    "reason": f"Adding dead falsy branch in guard script {relpath} is blocked.",
                    "override": override,
                }
            )
        prev_added_or_ctx = content
    return findings, expired_notes


def check_all_pr_policy_diff(
    repo_root: Path | str,
    git_range: str = "HEAD",
    *,
    pr_labels: str | Sequence[str] | None = None,
    ops_dir: Path | str | None = None,
    today: datetime.date | None = None,
) -> dict[str, Any]:
    """Scan watched policy/workflow/guard/lint files in a git diff for silent circumvention."""
    root = Path(repo_root)
    labels = _parse_pr_labels(pr_labels if pr_labels is not None else os.environ.get("PR_LABELS"))
    has_label_override = _POLICY_OVERRIDE_LABEL in labels

    ns_proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "diff", "--name-status", git_range],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **windows_silent_subprocess_kwargs(),
    )
    if ns_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {ns_proc.stderr.strip()}")

    _base_ref, head_ref = _parse_git_range(git_range)
    checked_paths: list[str] = []
    all_findings: list[dict[str, Any]] = []
    expired_notes: list[dict[str, Any]] = []

    for raw_line in ns_proc.stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            old_p, new_p = parts[1], parts[2]
            if not _is_all_pr_watched_file(old_p) and not _is_all_pr_watched_file(new_p):
                continue
            checked_paths.extend([old_p, new_p])
            if _is_all_pr_watched_file(old_p) and not _is_all_pr_watched_file(new_p):
                all_findings.append(
                    {
                        "file": f"{old_p} -> {new_p}",
                        "rule": "watched_file_renamed_away",
                        "snippet": f"{status}\t{old_p}\t{new_p}",
                        "reason": f"Renaming protected policy file {old_p} to {new_p} is blocked without override.",
                    }
                )
            diff_out = rails_facade()._run_git_diff(root, git_range, (old_p, new_p))
            target_p = new_p
        elif len(parts) >= 2:
            target_p = parts[1]
            if not _is_all_pr_watched_file(target_p):
                continue
            checked_paths.append(target_p)
            diff_out = rails_facade()._run_git_diff(root, git_range, (target_p,))
        else:
            continue

        norm_target = target_p.replace("\\", "/").lower()
        if _is_workflow_yaml(norm_target):
            f_list, e_list = _scan_workflow_diff(target_p, status, diff_out, today=today)
            all_findings.extend(f_list)
            expired_notes.extend(e_list)
        elif norm_target in _ALL_PR_LINT_CONFIGS:
            after_text = None if status == "D" else _read_ref_or_disk(root, head_ref, target_p)
            f_list, e_list = _scan_lint_config_diff(
                target_p, status, diff_out, after_text=after_text, today=today
            )
            all_findings.extend(f_list)
            expired_notes.extend(e_list)
        elif norm_target in _ALL_PR_WATCHED_SCRIPTS:
            f_list, e_list = _scan_guard_script_diff(target_p, status, diff_out, today=today)
            all_findings.extend(f_list)
            expired_notes.extend(e_list)

    unoverridden: list[dict[str, Any]] = []
    overrides_applied: list[dict[str, Any]] = []
    for finding in all_findings:
        inline_ov = finding.get("override")
        if inline_ov is not None:
            overrides_applied.append({**finding, "override": inline_ov})
        elif has_label_override:
            overrides_applied.append(
                {**finding, "override": {"type": "pr_label", "label": _POLICY_OVERRIDE_LABEL}}
            )
        else:
            unoverridden.append(finding)

    if unoverridden:
        first = unoverridden[0]
        extra = f" (+{len(unoverridden) - 1} more)" if len(unoverridden) > 1 else ""
        reason = f"{first['reason']}{extra}"
        if expired_notes:
            reason = f"{reason} [expired override note: {expired_notes[0]['reason']}]"
        _raise_violation(
            ops_dir,
            "NC-RAIL-07",
            first["file"],
            reason,
            details={
                "mode": "all-pr",
                "findings": unoverridden,
                "overrides_applied": overrides_applied,
                "expired_overrides": expired_notes,
                "pr_labels": labels,
            },
        )

    return {
        "ok": True,
        "exit_code": 0,
        "mode": "all-pr",
        "git_range": git_range,
        "files_checked": checked_paths,
        "overrides_applied": overrides_applied,
        "expired_overrides": expired_notes,
        "pr_labels": labels,
    }


def check_git_diff_immutable(
    repo_root: Path | str,
    git_range: str = "HEAD",
    *,
    ops_dir: Path | str | None = None,
    mode: str = "autonomous-rsi",
    pr_labels: str | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate all changed files in ``git diff <git_range>`` against NC-RAIL-01..07."""
    if mode == "all-pr":
        return check_all_pr_policy_diff(
            repo_root,
            git_range,
            pr_labels=pr_labels,
            ops_dir=ops_dir,
        )
    if mode != "autonomous-rsi":
        raise ValueError(f"Unsupported mode: {mode!r} (expected 'all-pr' or 'autonomous-rsi')")
    root = Path(repo_root)
    ns_proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "diff", "--name-status", git_range],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **windows_silent_subprocess_kwargs(),
    )
    if ns_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {ns_proc.stderr.strip()}")
    refs = _parse_git_range(git_range)
    checked_paths: list[str] = []
    for raw_line in ns_proc.stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if line:
            checked_paths.extend(_check_git_status_entry(root, git_range, refs, line.split("\t"), ops_dir))
    return {
        "ok": True,
        "exit_code": 0,
        "mode": "autonomous-rsi",
        "git_range": git_range,
        "files_checked": checked_paths,
    }
