#!/usr/bin/env python3
"""AST-based ratchet gate for unannotated silent exception handlers.

Pure Python 3.10+ stdlib only. Scans Python ASTs for bare ``except:`` and
``except Exception:`` / ``except BaseException:`` handlers whose body consists
only of ``pass``, ``...``, ``return`` / ``return None``, or ``continue``
without an explicit ``# fractalpus:silent-except-ok(<reason>)`` annotation.

Exits 1 whenever any checked file exceeds its baseline ceiling (default: 0).
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

ANNOTATION_RE = re.compile(r"#\s*fractalpus:silent-except-ok\(\s*[^)\s][^)]*\)")
_BROAD_EXCEPTION_NAMES: frozenset[str] = frozenset({"Exception", "BaseException"})


@dataclass(frozen=True)
class SilentExceptFinding:
    """Single unannotated silent exception handler finding."""

    file: str
    line: int
    end_line: int
    kind: str
    body_summary: str


def _is_broad_handler_type(exc_type: ast.expr | None) -> str | None:
    """Return handler label if bare ``except:`` or catching Exception/BaseException."""
    if exc_type is None:
        return "bare_except"
    if isinstance(exc_type, ast.Name) and exc_type.id in _BROAD_EXCEPTION_NAMES:
        return exc_type.id
    if isinstance(exc_type, ast.Attribute) and exc_type.attr in _BROAD_EXCEPTION_NAMES:
        return exc_type.attr
    if isinstance(exc_type, ast.Tuple):
        for elt in exc_type.elts:
            found = _is_broad_handler_type(elt)
            if found is not None:
                return found
    return None


def _silent_stmt_kind(stmt: ast.stmt) -> str | None:
    """Return label if statement is silent (pass, ..., return/return None, continue)."""
    if isinstance(stmt, ast.Pass):
        return "pass"
    if isinstance(stmt, ast.Continue):
        return "continue"
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return "ellipsis"
    if isinstance(stmt, ast.Return) and (
        stmt.value is None
        or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
    ):
        return "return_none"
    return None


def _has_ok_annotation(lines: Sequence[str], handler: ast.ExceptHandler) -> bool:
    """Check for ``# fractalpus:silent-except-ok(<reason>)`` on/above/inside handler."""
    start_idx = max(0, handler.lineno - 2)
    end_line = getattr(handler, "end_lineno", None) or handler.lineno
    end_idx = min(len(lines), end_line)
    for idx in range(start_idx, end_idx):
        if ANNOTATION_RE.search(lines[idx]):
            return True
    return False


def scan_source(source: str, *, file_label: str = "<string>") -> list[SilentExceptFinding]:
    """Scan Python source text and return unannotated silent exception findings."""
    tree = ast.parse(source, filename=file_label)
    lines = source.splitlines()
    findings: list[SilentExceptFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        kind = _is_broad_handler_type(node.type)
        if kind is None or not node.body:
            continue
        stmt_kinds = [_silent_stmt_kind(stmt) for stmt in node.body]
        if any(sk is None for sk in stmt_kinds):
            continue
        if _has_ok_annotation(lines, node):
            continue
        end_line = getattr(node, "end_lineno", None) or node.lineno
        findings.append(
            SilentExceptFinding(
                file=file_label,
                line=node.lineno,
                end_line=end_line,
                kind=kind,
                body_summary=",".join(str(sk) for sk in stmt_kinds),
            )
        )
    findings.sort(key=lambda f: (f.file, f.line))
    return findings


def scan_file(path: Path, *, repo_root: Path | None = None) -> list[SilentExceptFinding]:
    """Scan a single Python file on disk."""
    label = str(path)
    if repo_root is not None:
        try:
            label = path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            label = path.as_posix()
    source = path.read_text(encoding="utf-8-sig")
    return scan_source(source, file_label=label)


def _git_changed_py_files(repo_root: Path, base: str) -> list[Path]:
    """Return touched ``.py`` files relative to ``base...HEAD``."""
    proc = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git diff against {base!r} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    paths: list[Path] = []
    for raw in proc.stdout.splitlines():
        rel = raw.strip()
        if not rel or not rel.endswith(".py"):
            continue
        cand = repo_root / rel
        if cand.is_file():
            paths.append(cand)
    return paths


def _load_baseline(baseline_path: Path | None) -> dict[str, int]:
    """Load optional JSON baseline mapping relative file/dir paths to max counts."""
    if baseline_path is None:
        return {}
    raw = json.loads(baseline_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise TypeError(f"Baseline file {baseline_path} must contain a JSON object.")
    mapping = raw.get("files") if isinstance(raw.get("files"), dict) else raw
    result: dict[str, int] = {}
    for key, val in mapping.items():
        if isinstance(key, str) and isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            result[key.replace("\\", "/")] = val
    return result


def _baseline_for_file(rel_path: str, baseline: dict[str, int]) -> int:
    """Resolve monotonic ceiling for a file (exact match, else longest dir prefix, else 0)."""
    norm = rel_path.replace("\\", "/")
    if norm in baseline:
        return baseline[norm]
    best_prefix = ""
    best_val = 0
    for key, val in baseline.items():
        prefix = key.rstrip("/") + "/"
        if norm.startswith(prefix) and len(prefix) > len(best_prefix):
            best_prefix = prefix
            best_val = val
    return best_val


def evaluate_files(
    files: Sequence[Path],
    *,
    repo_root: Path,
    baseline: dict[str, int] | None = None,
) -> dict[str, object]:
    """Evaluate files against baseline ceilings and return structured report dict."""
    eff_baseline = baseline or {}
    file_reports: list[dict[str, object]] = []
    violations: list[dict[str, object]] = []
    all_findings: list[dict[str, object]] = []

    for path in files:
        try:
            rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            rel = path.as_posix()
        findings = scan_file(path, repo_root=repo_root)
        allowed = _baseline_for_file(rel, eff_baseline)
        count = len(findings)
        finding_dicts = [asdict(f) for f in findings]
        all_findings.extend(finding_dicts)
        entry: dict[str, object] = {
            "file": rel,
            "count": count,
            "baseline": allowed,
            "passed": count <= allowed,
            "findings": finding_dicts,
        }
        file_reports.append(entry)
        if count > allowed:
            violations.append(entry)

    return {
        "schema_version": "1.0",
        "checked_files": len(file_reports),
        "total_findings": len(all_findings),
        "violations": violations,
        "files": file_reports,
        "passed": len(violations) == 0,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="AST ratchet gate for unannotated silent exception handlers."
    )
    parser.add_argument("--files", nargs="*", default=None, help="Explicit Python files to scan.")
    parser.add_argument("--base", default=None, help="Git base ref for changed Python files.")
    parser.add_argument("--repo-root", type=Path, default=Path("."), help="Repository root path.")
    parser.add_argument("--baseline", type=Path, default=None, help="Optional JSON baseline file.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    baseline = _load_baseline(args.baseline)

    target_files: list[Path] = []
    if args.files:
        for raw in args.files:
            cand = Path(raw)
            if not cand.is_absolute():
                cand = repo_root / cand
            if cand.is_file() and cand.suffix == ".py":
                target_files.append(cand)
    elif args.base:
        target_files = _git_changed_py_files(repo_root, args.base)

    report = evaluate_files(target_files, repo_root=repo_root, baseline=baseline)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        for entry in report["files"]:  # type: ignore[index]
            status = "PASS" if entry["passed"] else "FAIL"
            print(
                f"{status}: {entry['file']} (silent_except={entry['count']}, baseline={entry['baseline']})"
            )
            for finding in entry["findings"]:
                print(
                    f"  - {finding['file']}:{finding['line']} [{finding['kind']}] body={finding['body_summary']}"
                )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
