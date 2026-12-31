"""Fast, zero-dependency static AST and diff-elegance analyzer."""
from __future__ import annotations

import argparse
import ast
import json
import math
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

__all__ = [
    "analyze_file_elegance",
    "analyze_source_elegance",
    "check_elegance_regression",
    "audit_changed_elegance",
    "main",
]

_CONTROL_FLOW_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.With,
    ast.AsyncWith,
)

_MAX_PARAMS_P2 = 6
_MAX_PARAMS_P1 = 9
_P1_PENALTY = 15
_P2_PENALTY = 5


def _make_finding(
    severity: str,
    rule: str,
    symbol: str,
    line: int,
    message: str,
    suggestion: str,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "rule": rule,
        "symbol": symbol,
        "line": line,
        "message": message,
        "suggestion": suggestion,
    }


def _compute_score(p1_count: int, p2_count: int) -> int:
    if (
        isinstance(p1_count, bool)
        or not isinstance(p1_count, int)
        or p1_count < 0
    ):
        raise ValueError(f"p1_count must be a non-negative int, got {p1_count!r}")
    if (
        isinstance(p2_count, bool)
        or not isinstance(p2_count, int)
        or p2_count < 0
    ):
        raise ValueError(f"p2_count must be a non-negative int, got {p2_count!r}")
    raw = 100 - (p1_count * _P1_PENALTY) - (p2_count * _P2_PENALTY)
    return max(0, min(100, raw))


def _validate_thresholds(
    max_func_lines: int,
    max_nesting: int,
    min_dup_lines: int,
) -> None:
    if isinstance(max_func_lines, bool) or not isinstance(max_func_lines, int) or max_func_lines < 1:
        raise ValueError(f"max_func_lines must be an int >= 1, got {max_func_lines!r}")
    if isinstance(max_nesting, bool) or not isinstance(max_nesting, int) or max_nesting < 1:
        raise ValueError(f"max_nesting must be an int >= 1, got {max_nesting!r}")
    if isinstance(min_dup_lines, bool) or not isinstance(min_dup_lines, int) or min_dup_lines < 0:
        raise ValueError(f"min_dup_lines must be an int >= 0, got {min_dup_lines!r}")


def _build_report(
    path: Path | str,
    findings: list[dict[str, Any]],
    metrics: dict[str, int],
) -> dict[str, Any]:
    p1_count = sum(1 for f in findings if f["severity"] == "p1")
    p2_count = sum(1 for f in findings if f["severity"] == "p2")
    return {
        "path": str(path),
        "elegance_score": _compute_score(p1_count, p2_count),
        "p1_count": p1_count,
        "p2_count": p2_count,
        "findings": findings,
        "metrics": metrics,
    }


def _max_nesting_depth(node: ast.AST, current_depth: int = 0) -> int:
    """Return the maximum control-flow nesting depth under ``node``."""
    max_depth = current_depth
    for child in ast.iter_child_nodes(node):
        next_depth = current_depth + (1 if isinstance(child, _CONTROL_FLOW_NODES) else 0)
        child_depth = _max_nesting_depth(child, next_depth)
        if child_depth > max_depth:
            max_depth = child_depth
    return max_depth


def _count_parameters(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count positional, regular, and keyword-only parameters excluding leading self/cls."""
    args = func_node.args
    positional = list(args.posonlyargs) + list(args.args)
    if positional and positional[0].arg in ("self", "cls"):
        positional = positional[1:]
    return len(positional) + len(args.kwonlyargs)


def _find_duplicate_blocks(
    source_lines: list[str],
    min_dup_lines: int,
) -> list[dict[str, Any]]:
    """Detect non-overlapping duplicate normalized line windows within a file."""
    if min_dup_lines <= 0:
        return []

    normalized: list[tuple[int, str]] = []
    for idx, raw_line in enumerate(source_lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        normalized.append((idx, " ".join(stripped.split())))

    if len(normalized) < min_dup_lines * 2:
        return []

    seen: dict[tuple[str, ...], int] = {}
    reported_starts: set[int] = set()
    findings: list[dict[str, Any]] = []

    for i in range(len(normalized) - min_dup_lines + 1):
        window = tuple(text for _, text in normalized[i : i + min_dup_lines])
        first_idx = seen.get(window)
        if first_idx is None:
            seen[window] = i
            continue
        if i >= first_idx + min_dup_lines and first_idx not in reported_starts:
            first_line = normalized[first_idx][0]
            dup_line = normalized[i][0]
            reported_starts.add(first_idx)
            findings.append(
                _make_finding(
                    severity="p2",
                    rule="duplicate_block",
                    symbol="<module>",
                    line=dup_line,
                    message=(
                        f"Duplicate block of {min_dup_lines}+ lines "
                        f"(matches lines starting at {first_line})."
                    ),
                    suggestion="Extract the repeated logic into a shared helper function.",
                )
            )
    return findings


def _check_missing_docstring(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    kind: str,
) -> dict[str, Any] | None:
    if node.name.startswith("_") or ast.get_docstring(node):
        return None
    return _make_finding(
        severity="p2",
        rule="missing_docstring",
        symbol=node.name,
        line=node.lineno,
        message=f"Public {kind} '{node.name}' is missing a docstring.",
        suggestion=f"Add a concise docstring describing the {kind}.",
    )


def _check_function_node(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    max_func_lines: int,
    max_nesting: int,
) -> tuple[list[dict[str, Any]], int, int]:
    """Analyze a single function/async function AST node."""
    findings: list[dict[str, Any]] = []
    end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
    func_len = end_line - node.lineno + 1

    depth = _max_nesting_depth(node)
    if depth > max_nesting:
        severity = "p1" if depth > max_nesting + 2 else "p2"
        findings.append(
            _make_finding(
                severity=severity,
                rule="excessive_nesting",
                symbol=node.name,
                line=node.lineno,
                message=(
                    f"Function '{node.name}' has nesting depth {depth} "
                    f"(limit: {max_nesting})."
                ),
                suggestion="Use early returns or extract nested blocks into helpers.",
            )
        )

    param_count = _count_parameters(node)
    if param_count > _MAX_PARAMS_P2:
        severity = "p1" if param_count > _MAX_PARAMS_P1 else "p2"
        findings.append(
            _make_finding(
                severity=severity,
                rule="too_many_parameters",
                symbol=node.name,
                line=node.lineno,
                message=(
                    f"Function '{node.name}' has {param_count} parameters "
                    f"(limit: {_MAX_PARAMS_P2})."
                ),
                suggestion="Group related parameters into a dataclass or config object.",
            )
        )

    doc_finding = _check_missing_docstring(node, "function")
    if doc_finding is not None:
        findings.append(doc_finding)
    return findings, func_len, depth


def _empty_metrics(line_count: int = 0) -> dict[str, int]:
    return {
        "func_count": 0,
        "class_count": 0,
        "line_count": line_count,
        "max_nesting": 0,
        "max_func_lines": 0,
    }


def _p1_signature(finding: dict[str, Any]) -> tuple[str, ...]:
    symbol = str(finding["symbol"])
    rule = str(finding["rule"])
    if symbol in ("<file>", "<module>"):
        return (rule, symbol, str(finding["message"]))
    return (rule, symbol)


def analyze_source_elegance(
    source: str,
    path: str = "<memory>",
    *,
    max_func_lines: int = 60,
    max_nesting: int = 4,
    min_dup_lines: int = 5,
) -> dict[str, Any]:
    """Analyze Python source code in memory for AST elegance and structural issues.

    Handles syntax errors gracefully by returning a structured P1 finding instead
    of raising.
    """
    if not isinstance(source, str):
        raise TypeError(f"source must be str, got {type(source).__name__}")
    _validate_thresholds(max_func_lines, max_nesting, min_dup_lines)
    source_lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return _build_report(
            path,
            [
                _make_finding(
                    "p1",
                    "syntax_error",
                    "<file>",
                    exc.lineno or 1,
                    f"SyntaxError: {exc.msg}",
                    "Fix the syntax error so AST analysis can proceed.",
                )
            ],
            _empty_metrics(len(source_lines)),
        )

    findings: list[dict[str, Any]] = []
    func_count = class_count = file_max_nesting = file_max_func_lines = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            class_count += 1
            doc_finding = _check_missing_docstring(node, "class")
            if doc_finding is not None:
                findings.append(doc_finding)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_count += 1
            fn_findings, fn_len, depth = _check_function_node(node, max_func_lines, max_nesting)
            findings.extend(fn_findings)
            file_max_func_lines = max(file_max_func_lines, fn_len)
            file_max_nesting = max(file_max_nesting, depth)

    findings.extend(_find_duplicate_blocks(source_lines, min_dup_lines))
    return _build_report(
        path,
        findings,
        {
            "func_count": func_count,
            "class_count": class_count,
            "line_count": len(source_lines),
            "max_nesting": file_max_nesting,
            "max_func_lines": file_max_func_lines,
        },
    )


def check_elegance_regression(
    before_source: str | None, after_source: str, path: str = "<memory>", *,
    max_func_lines: int = 60, max_nesting: int = 4, min_dup_lines: int = 5,
) -> dict[str, Any]:
    """Compare before/after Python source to detect newly introduced P1 violations.

    Pre-existing P1 findings in unchanged functions are subtracted using multiset
    difference so legacy debt does not trigger false regressions.
    """
    if before_source is not None and not isinstance(before_source, str):
        raise TypeError(f"before_source must be str or None, got {type(before_source).__name__}")
    if not isinstance(after_source, str):
        raise TypeError(f"after_source must be str, got {type(after_source).__name__}")
    _validate_thresholds(max_func_lines, max_nesting, min_dup_lines)
    opts = {
        "max_func_lines": max_func_lines,
        "max_nesting": max_nesting,
        "min_dup_lines": min_dup_lines,
    }
    after_report = analyze_source_elegance(after_source, path, **opts)
    after_p1 = [f for f in after_report["findings"] if f["severity"] == "p1"]

    if before_source is None:
        before_p1_count = 0
        before_score = 100
        new_p1_findings = after_p1
    else:
        before_report = analyze_source_elegance(before_source, path, **opts)
        before_p1_count = before_report["p1_count"]
        before_score = before_report["elegance_score"]
        before_counts = Counter(
            _p1_signature(f) for f in before_report["findings"] if f["severity"] == "p1"
        )
        remaining = Counter(_p1_signature(f) for f in after_p1) - before_counts
        new_p1_findings = []
        for finding in after_p1:
            sig = _p1_signature(finding)
            if remaining[sig] > 0:
                new_p1_findings.append(finding)
                remaining[sig] -= 1

    return {
        "ok": len(new_p1_findings) == 0,
        "new_p1_count": len(new_p1_findings),
        "before_p1_count": before_p1_count,
        "after_p1_count": after_report["p1_count"],
        "before_score": before_score,
        "after_score": after_report["elegance_score"],
        "score_delta": after_report["elegance_score"] - before_score,
        "new_p1_findings": new_p1_findings,
        "after_report": after_report,
    }


def analyze_file_elegance(
    path: Path,
    *,
    max_func_lines: int = 60,
    max_nesting: int = 4,
    min_dup_lines: int = 5,
) -> dict[str, Any]:
    """Analyze a single Python file for AST elegance and structural issues.

    Handles missing files, non-UTF-8 encodings, and syntax errors gracefully by
    returning a structured finding instead of raising.
    """
    _validate_thresholds(max_func_lines, max_nesting, min_dup_lines)
    file_path = Path(path)

    if not file_path.is_file():
        return _build_report(
            file_path,
            [_make_finding("p1", "missing_file", "<file>", 1, f"File does not exist: {file_path}", "Ensure the path exists before running the elegance gate.")],
            _empty_metrics(),
        )

    try:
        source = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _build_report(
            file_path,
            [_make_finding("p1", "read_error", "<file>", 1, f"Unable to read UTF-8 source: {exc}", "Save the file as valid UTF-8 text.")],
            _empty_metrics(),
        )

    return analyze_source_elegance(
        source,
        str(file_path),
        max_func_lines=max_func_lines,
        max_nesting=max_nesting,
        min_dup_lines=min_dup_lines,
    )


def _discover_changed_py_files(repo_root: Path) -> tuple[list[Path], list[str]]:
    """Discover changed and untracked Python files via git."""
    commands = (
        ["git", "diff", "--name-only", "HEAD"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    rel_paths: set[str] = set()
    errors: list[str] = []
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{' '.join(cmd)} failed: {exc}")
            continue
        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            errors.append(
                f"{' '.join(cmd)} exited {proc.returncode}"
                + (f": {stderr}" if stderr else "")
            )
            continue
        for line in proc.stdout.splitlines():
            item = line.strip()
            if item.endswith(".py"):
                rel_paths.add(item)
    return [repo_root / p for p in sorted(rel_paths)], errors


def audit_changed_elegance(
    repo_root: Path,
    files: list[Path] | None = None,
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Audit changed (or explicitly specified) Python files for elegance.

    Returns an aggregate report with average ``elegance_score``, total ``p1_count``
    and ``p2_count``, per-file results in ``files``, ``strict``, and ``ok``.
    """
    if not isinstance(strict, bool):
        raise TypeError(f"strict must be bool, got {type(strict).__name__}")
    root = Path(repo_root)
    git_errors: list[str] = []
    if files is None:
        candidates, git_errors = _discover_changed_py_files(root)
    else:
        candidates = [Path(f) if Path(f).is_absolute() else root / f for f in files]

    results: list[dict[str, Any]] = []
    for candidate in candidates:
        if files is not None and not candidate.is_file():
            results.append(analyze_file_elegance(candidate))
        elif candidate.suffix == ".py" and candidate.is_file():
            results.append(analyze_file_elegance(candidate))

    if git_errors:
        results.append(
            {
                "path": str(root),
                "elegance_score": 0,
                "p1_count": 1,
                "p2_count": 0,
                "findings": [
                    _make_finding(
                        "p1",
                        "git_error",
                        "<git>",
                        1,
                        "; ".join(git_errors),
                        "Fix the git repository error so changed files can be discovered.",
                    )
                ],
                "metrics": {
                    "func_count": 0,
                    "class_count": 0,
                    "line_count": 0,
                    "max_nesting": 0,
                    "max_func_lines": 0,
                },
            }
        )

    p1_count = sum(r["p1_count"] for r in results)
    p2_count = sum(r["p2_count"] for r in results)
    if results:
        avg_score = round(sum(r["elegance_score"] for r in results) / len(results), 2)
    else:
        avg_score = 0 if git_errors else 100
    if not math.isfinite(avg_score):
        raise ValueError(f"avg_score must be finite, got {avg_score!r}")

    has_blocking_error = any(
        f["rule"] in {"syntax_error", "git_error", "read_error", "missing_file"}
        for r in results
        for f in r["findings"]
    )
    ok = (p1_count == 0 and not has_blocking_error) if strict else (not has_blocking_error)
    return {
        "elegance_score": avg_score,
        "p1_count": p1_count,
        "p2_count": p2_count,
        "files": results,
        "strict": strict,
        "ok": ok,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="elegance-gate",
        description="Static AST and diff-elegance analyzer for Python files.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root directory (default: .).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the audit result as JSON.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any P1 findings are reported.",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Explicit Python file paths to analyze instead of git diff discovery.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the elegance gate CLI and return an exit status code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    file_paths = [Path(p) for p in args.files] if args.files is not None else None
    result = audit_changed_elegance(Path(args.repo), files=file_paths, strict=args.strict)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "OK" if result["ok"] else "FAIL"
        print(
            f"Elegance Gate [{status}] score={result['elegance_score']} "
            f"files={len(result['files'])} p1={result['p1_count']} p2={result['p2_count']}"
        )
        for file_report in result["files"]:
            for finding in file_report["findings"]:
                print(
                    f"  [{finding['severity'].upper()}] {file_report['path']}:{finding['line']} "
                    f"{finding['rule']} ({finding['symbol']}): {finding['message']}"
                )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
