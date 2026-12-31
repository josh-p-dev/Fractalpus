from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import subprocess
from typing import Any

from fractalpus.auditor_cells._constants import (
    DETECTOR_TDD_SLOP_GUARD,
    SCHEMA_VERSION,
    _facade_attr,
)
from fractalpus.auditor_cells.config_and_io import (
    _collect_python_target_files,
    _display_path,
    _read_text_safe,
)
from fractalpus.auditor_cells.tdd_slop_extractor import extract_tdd_slop_guard_evidence
from fractalpus.auditor_cells.tdd_slop_helpers import _SLOP_HUNK_RE
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _parse_unified_diff_lines(diff_text: str) -> dict[str, set[int]]:
    added_lines: dict[str, set[int]] = {}
    current_path: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:].strip()
            added_lines.setdefault(current_path, set())
        elif line.startswith("@@ ") and current_path is not None:
            match = _SLOP_HUNK_RE.match(line)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count > 0:
                added_lines[current_path].update(range(start, start + count))
    return added_lines


def _load_slop_baseline(baseline_path: Path) -> set[str]:
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    if isinstance(data, list) and all(isinstance(item, str) for item in data):
        return set(data)
    if isinstance(data, dict):
        fps = data.get("fingerprints")
        if isinstance(fps, list) and all(isinstance(item, str) for item in fps):
            return set(fps)
    raise ValueError("Baseline JSON must be a list of fingerprint strings or {'fingerprints': [...]}.")


def _slop_summary(findings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_severity: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0}
    by_rule: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for item in findings:
        sev = str(item.get("severity", "P1"))
        by_severity[sev] = by_severity.get(sev, 0) + 1
        rule = str(item.get("rule", ""))
        by_rule[rule] = by_rule.get(rule, 0) + 1
        kind = str(item.get("kind", ""))
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        "total_findings": len(findings),
        "by_severity": by_severity,
        "by_rule": by_rule,
        "by_kind": by_kind,
    }


def scan_tdd_slop_guard(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
    diff_base: str | None = None,
    baseline_path: Path | str | None = None,
    strict: bool = True,
) -> dict[str, Any]:
    """Run the fail-closed AST ``TDD_SLOP_GUARD`` scanner over test files."""
    root = Path(repo_root).resolve()
    baseline_str = str(baseline_path) if baseline_path is not None else None

    def _error_result(message: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "detector": DETECTOR_TDD_SLOP_GUARD,
            "repo_root": str(root),
            "passed": False,
            "strict": strict,
            "diff_base": diff_base,
            "baseline_path": baseline_str,
            "scanned_files": 0,
            "findings": [],
            "parse_errors": [],
            "exit_code": 2,
            "error": message,
            "summary": _slop_summary([]),
        }

    suppressed_fps: set[str] = set()
    if baseline_path is not None:
        bp = Path(baseline_path)
        if not bp.is_absolute():
            bp = root / bp
        try:
            suppressed_fps = _facade_attr("_load_slop_baseline", _load_slop_baseline)(bp)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return _error_result(f"Failed to load baseline '{baseline_path}': {exc}")

    diff_lines_by_path: dict[str, set[int]] | None = None
    if diff_base is not None:
        diff_scope = [str(p) for p in target_paths] if target_paths else ["tests/"]
        cmd = ["git", "diff", "-U0", f"{diff_base}...HEAD", "--", *diff_scope]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except OSError as exc:
            return _error_result(f"Failed to run git diff for diff_base '{diff_base}': {exc}")
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "git diff failed").strip()
            return _error_result(f"Unable to resolve diff_base '{diff_base}': {err}")
        diff_lines_by_path = _parse_unified_diff_lines(proc.stdout)

    if diff_lines_by_path is not None:
        files = [
            root / rel
            for rel in sorted(diff_lines_by_path)
            if rel.endswith(".py") and (root / rel).is_file()
        ]
    else:
        effective_targets: Sequence[Path | str] = target_paths if target_paths is not None else [root / "tests"]
        files = _facade_attr("_collect_python_target_files", _collect_python_target_files)(root, effective_targets)

    findings: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []

    for file_path in files:
        rel = _display_path(file_path, root)
        text = _read_text_safe(file_path)
        if text is None:
            continue
        try:
            file_findings = _facade_attr("extract_tdd_slop_guard_evidence", extract_tdd_slop_guard_evidence)(text, path=rel)
        except (SyntaxError, ValueError) as exc:
            parse_errors.append({"path": rel, "error": str(exc)})
            continue
        if diff_lines_by_path is not None:
            allowed_lines = diff_lines_by_path.get(rel, set())
            file_findings = [f for f in file_findings if f["line"] in allowed_lines]
        if suppressed_fps:
            file_findings = [f for f in file_findings if f["fingerprint"] not in suppressed_fps]
        findings.extend(file_findings)

    has_blocking = bool(findings) or (strict and bool(parse_errors))
    passed = not has_blocking
    exit_code = 0 if passed else 1

    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_TDD_SLOP_GUARD,
        "repo_root": str(root),
        "passed": passed,
        "strict": strict,
        "diff_base": diff_base,
        "baseline_path": baseline_str,
        "scanned_files": len(files),
        "findings": findings,
        "parse_errors": parse_errors,
        "exit_code": exit_code,
        "summary": _slop_summary(findings),
    }
