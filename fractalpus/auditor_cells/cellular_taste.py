"""Amdahl / Cellular-Taste PR physics diff auditing cell."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import datetime
from pathlib import Path
import re
import subprocess
from typing import Any

from fractalpus.auditor_cells._constants import (
    DETECTOR_CELLULAR_TASTE_BLOAT,
    SCHEMA_VERSION,
    _facade_attr,
)
from fractalpus.auditor_cells.anti_fossilization_jev import (
    JEV_DEFAULT_MODEL,
    _append_graveyard_antibody,
    _fallback_jev_result,
    judge_anti_fossilization_diff,
)
from fractalpus.auditor_cells.config_and_io import _read_text_safe
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_CELLULAR_HASH_COMMENT_SUFFIXES: frozenset[str] = frozenset({
    ".py", ".sh", ".bash", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".rb",
})
_CELLULAR_SLASH_COMMENT_SUFFIXES: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".c", ".h", ".cc", ".cpp", ".java", ".kt", ".cs", ".swift",
})
_CELLULAR_HANDLER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bdef\s+(?:cmd|handle)_[A-Za-z0-9_]*\s*\("),
    re.compile(r"\b(?:subparsers\.)?add_parser\s*\("),
    re.compile(r"^\s*@(?:app|router)\.[A-Za-z0-9_]+\s*\("),
    re.compile(r"^\s*(?:case|match)\s+.+[:{]"),
)
_CELLULAR_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _skipped_cellular_taste(diff_base: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
        "checked": False,
        "passed": True,
        "skipped_reason": "diff_base not provided",
        "diff_base": diff_base,
        "findings": [],
        "summary": {
            "total_findings": 0,
            "by_severity": {"P0": 0, "P1": 0, "P2": 0},
        },
    }


def _cellular_taste_error(root: Path, diff_base: str, error: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
        "repo_root": str(root),
        "checked": False,
        "passed": False,
        "diff_base": diff_base,
        "exit_code": 2,
        "error": error,
        "findings": [],
        "summary": {
            "total_findings": 0,
            "by_severity": {"P0": 0, "P1": 0, "P2": 0},
        },
    }


def _is_cellular_comment_line(stripped: str, suffix: str) -> bool:
    if suffix in _CELLULAR_HASH_COMMENT_SUFFIXES:
        return stripped.startswith("#")
    if suffix in _CELLULAR_SLASH_COMMENT_SUFFIXES:
        return (
            stripped.startswith("//")
            or (stripped.startswith("/*") and stripped.endswith("*/"))
            or stripped.startswith("/*")
            or stripped.startswith("*")
        )
    return False


def _cellular_remediation(posix_path: str) -> str:
    suffix = Path(posix_path).suffix.lower()
    if suffix == ".py":
        cell_path = "commands/<feature>.py"
    elif suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
        cell_path = f"plugins/<feature>{suffix}"
    elif suffix == ".rs":
        cell_path = "probes/<feature>.rs"
    elif suffix == ".go":
        cell_path = "pkg/cells/<feature>.go"
    else:
        cell_path = f"cells/<feature>{suffix}"
    return (
        f"Strangler-Fig: extract new feature logic or handlers out of {posix_path} into a "
        f"self-registering cell such as {cell_path}, keeping only minimal dispatch wiring here."
    )


def _parse_cellular_diff(diff_text: str) -> dict[str, dict[str, Any]]:
    """Parse unified -U0 diff text into added (line_no, text) tuples and removed line counts."""
    parsed: dict[str, dict[str, Any]] = {}
    current_path: str | None = None
    next_line = 0
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_path = None
                continue
            if target.startswith("b/"):
                target = target[2:]
            current_path = target.replace("\\", "/")
            parsed.setdefault(current_path, {"added": [], "removed": 0})
            continue
        hunk = _CELLULAR_HUNK_RE.match(raw_line)
        if hunk:
            next_line = int(hunk.group(1))
            continue
        if current_path is None:
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++ "):
            parsed[current_path]["added"].append((next_line, raw_line[1:]))
            next_line += 1
        elif raw_line.startswith("-") and not raw_line.startswith("--- "):
            parsed[current_path]["removed"] += 1
    return parsed


def audit_cellular_taste_diff(
    repo_root: Path | str = ".",
    *,
    diff_base: str = "origin/main",
    target_paths: Sequence[Path | str] | None = None,
    live_jev: bool = True,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    graveyard_path: Path | str | None = None,
    record_graveyard: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Advisory Amdahl / Cellular-Taste PR Physics Check on modified files vs diff_base."""
    root = Path(repo_root).resolve()
    name_status_cmd = ["git", "diff", "--name-status", f"{diff_base}...HEAD"]
    if target_paths:
        rel_targets: list[str] = []
        for raw_target in target_paths:
            tp = Path(raw_target)
            if not tp.is_absolute():
                tp = (root / tp).resolve()
            else:
                tp = tp.resolve()
            try:
                rel_targets.append(tp.relative_to(root).as_posix())
            except ValueError:
                rel_targets.append(str(raw_target))
        name_status_cmd.extend(["--", *rel_targets])

    try:
        status_proc = subprocess.run(
            name_status_cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError as exc:
        return _cellular_taste_error(root, diff_base, f"Failed to run git diff: {exc}")
    if status_proc.returncode != 0:
        err = (status_proc.stderr or status_proc.stdout or "git diff failed").strip()
        return _cellular_taste_error(root, diff_base, f"Unable to resolve diff_base '{diff_base}': {err}")

    modified_paths: list[str] = []
    for line in status_proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("M") and len(parts) >= 2:
            modified_paths.append(parts[1].replace("\\", "/"))
        elif status.startswith("R") and len(parts) >= 3:
            modified_paths.append(parts[2].replace("\\", "/"))

    findings: list[dict[str, Any]] = []
    by_severity: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0}
    diff_text = ""

    if modified_paths:
        diff_cmd = ["git", "diff", "-U0", f"{diff_base}...HEAD", "--", *modified_paths]
        try:
            diff_proc = subprocess.run(
                diff_cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except OSError as exc:
            return _cellular_taste_error(root, diff_base, f"Failed to run git diff -U0: {exc}")
        if diff_proc.returncode != 0:
            err = (diff_proc.stderr or diff_proc.stdout or "git diff -U0 failed").strip()
            return _cellular_taste_error(root, diff_base, f"git diff -U0 failed for '{diff_base}': {err}")

        diff_text = diff_proc.stdout
        diff_map = _parse_cellular_diff(diff_text)
        for posix_path in modified_paths:
            entry = diff_map.get(posix_path)
            if not entry:
                continue
            added_lines: list[tuple[int, str]] = entry["added"]
            removed_count: int = entry["removed"]
            suffix = Path(posix_path).suffix.lower()

            added_loc = 0
            new_handlers: list[str] = []
            first_code_line: int | None = None
            first_handler_line: int | None = None

            for line_no, text in added_lines:
                stripped = text.strip()
                if not stripped or _is_cellular_comment_line(stripped, suffix):
                    continue
                added_loc += 1
                if first_code_line is None:
                    first_code_line = line_no
                for pattern in _CELLULAR_HANDLER_PATTERNS:
                    match = pattern.search(text)
                    if match:
                        new_handlers.append(match.group(0).strip())
                        if first_handler_line is None:
                            first_handler_line = line_no
                        break

            base_loc: int | None = None
            try:
                show_proc = subprocess.run(
                    ["git", "show", f"{diff_base}:{posix_path}"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if show_proc.returncode == 0:
                    base_loc = len(show_proc.stdout.splitlines())
            except OSError:
                base_loc = None

            if base_loc is None:
                current_text = _facade_attr("_read_text_safe", _read_text_safe)(root / posix_path)
                current_lines = len(current_text.splitlines()) if current_text is not None else 0
                net_delta = len(added_lines) - removed_count
                base_loc = max(0, current_lines - net_delta)

            if base_loc > 600 and (added_loc > 80 or len(new_handlers) >= 1):
                first_relevant_line = first_handler_line or first_code_line or 1
                findings.append({
                    "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
                    "severity": "P2",
                    "path": posix_path,
                    "line": first_relevant_line,
                    "base_loc": base_loc,
                    "added_loc": added_loc,
                    "new_handlers": new_handlers,
                    "evidence": (
                        f"modified {posix_path} (base_loc={base_loc}, "
                        f"added_loc={added_loc}, new_handlers={len(new_handlers)})"
                    ),
                    "remediation": _cellular_remediation(posix_path),
                })
                by_severity["P2"] += 1

    if not modified_paths and jev_transport is None:
        anti_fossilization_judge = _facade_attr(
            "_fallback_jev_result", _fallback_jev_result
        )(
            model=JEV_DEFAULT_MODEL,
            jev_invoked=False,
            jev_status="skipped",
            fallback_reason="empty_diff",
        )
    else:
        anti_fossilization_judge = _facade_attr(
            "judge_anti_fossilization_diff", judge_anti_fossilization_diff
        )(
            diff_text,
            diff_base=diff_base,
            live_jev=live_jev,
            jev_transport=jev_transport,
        )

    graveyard_recorded = False
    if record_graveyard and (findings or anti_fossilization_judge.get("flagged")):
        target_graveyard: Path | None = None
        if graveyard_path is not None:
            target_graveyard = Path(graveyard_path)
        elif (root / ".ops").is_dir():
            target_graveyard = root / ".ops" / "graveyard.jsonl"
        if target_graveyard is not None:
            antibody_record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "record_type": "anti_fossilization_antibody",
                "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
                "diff_base": diff_base,
                "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "findings_count": len(findings),
                "paths": [f["path"] for f in findings],
                "flagged_axes": anti_fossilization_judge.get("flagged_axes", []),
                "scores": anti_fossilization_judge.get("scores", {}),
                "evaluation_source": anti_fossilization_judge["evaluation_source"],
            }
            graveyard_recorded = _facade_attr(
                "_append_graveyard_antibody", _append_graveyard_antibody
            )(target_graveyard, antibody_record)

    strict_block = bool(
        strict
        and anti_fossilization_judge.get("evaluation_source") == "hosted_jev"
        and anti_fossilization_judge.get("flagged") is True
    )
    passed = not strict_block
    exit_code = 1 if strict_block else 0

    return {
        "schema_version": SCHEMA_VERSION,
        "detector": DETECTOR_CELLULAR_TASTE_BLOAT,
        "repo_root": str(root),
        "checked": True,
        "passed": passed,
        "strict": bool(strict),
        "diff_base": diff_base,
        "exit_code": exit_code,
        "evaluation_source": anti_fossilization_judge["evaluation_source"],
        "anti_fossilization_judge": anti_fossilization_judge,
        "graveyard_recorded": bool(graveyard_recorded),
        "findings": findings,
        "summary": {
            "total_findings": len(findings),
            "by_severity": by_severity,
        },
    }
