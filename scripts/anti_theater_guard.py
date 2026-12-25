#!/usr/bin/env python3
"""Pure-stdlib AST static scanner for anti-theater and dynamic-import bugs.

Scans ``scripts/``, ``benchmarks/``, ``fractalpus/``, and ``hooks/``
(skipping test files) under ``--repo-root`` for three classes of defects:

1. ``sys_modules_clobber``: calling ``spec_from_file_location(...)`` and
   assigning ``sys.modules[...] = ...`` in the same function/scope without
   first checking ``sys.modules.get(...)`` or ``... in sys.modules``.
2. ``hardcoded_ablation_stub``: a function whose name contains ``ablat``
   (case-insensitive) returning a literal dict containing ``"passed": False``
   and ``"score": 0`` / ``0.0`` without calling a subprocess or other
   callable in the function body.
3. ``hardcoded_zero_safety_metric``: dict literals hardcoding
   ``"focus_theft_events": 0`` or ``"token_savings_pct": 100`` / ``100.0``
   in non-test production scripts.

Usage:
    python scripts/anti_theater_guard.py [--repo-root .] [--format json|text] [--strict]
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

SCAN_DIRS = ("scripts", "benchmarks", "fractalpus", "hooks")


def _is_test_path(path: Path) -> bool:
    name = path.name.lower()
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(part.lower() in {"test", "tests", "__pycache__"} for part in path.parts)


def _iter_target_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for subdir in SCAN_DIRS:
        base = repo_root / subdir
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            if _is_test_path(py_file.relative_to(repo_root)):
                continue
            files.append(py_file)
    return files


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_sys_modules_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _is_sys_modules_subscript(node: ast.AST) -> bool:
    return isinstance(node, ast.Subscript) and _is_sys_modules_attr(node.value)


def _is_sys_modules_get_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_sys_modules_attr(node.func.value)
    )


def _is_in_sys_modules_compare(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    if not any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
        return False
    return any(_is_sys_modules_attr(comp) for comp in node.comparators)


def _is_spec_from_file_location_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _call_name(node) == "spec_from_file_location"


def _is_zero_number(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, (int, float))
        and node.value == 0
    )


def _is_hundred_number(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, (int, float))
        and node.value == 100
    )


def _is_false_bool(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _dict_items(node: ast.Dict) -> dict[str, ast.AST]:
    items: dict[str, ast.AST] = {}
    for key, value in zip(node.keys, node.values):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            items[key.value] = value
    return items


def _walk_scope_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    """Yield nodes belonging directly to ``scope`` without descending into nested defs/classes."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _check_sys_modules_clobber(scope: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    has_spec_call = False
    has_guard = False
    clobber_lines: list[int] = []

    for node in _walk_scope_nodes(scope):
        if _is_spec_from_file_location_call(node):
            has_spec_call = True
        elif _is_sys_modules_get_call(node) or _is_in_sys_modules_compare(node):
            has_guard = True
        elif isinstance(node, ast.Assign):
            if any(_is_sys_modules_subscript(t) for t in node.targets):
                clobber_lines.append(getattr(node, "lineno", 1))
        elif isinstance(node, ast.AnnAssign):
            if _is_sys_modules_subscript(node.target):
                clobber_lines.append(getattr(node, "lineno", 1))

    if has_spec_call and clobber_lines and not has_guard:
        scope_name = getattr(scope, "name", "<module>")
        return [
            {
                "rule": "sys_modules_clobber",
                "file": rel_path,
                "line": clobber_lines[0],
                "message": (
                    f"{scope_name}: spec_from_file_location() paired with "
                    "sys.modules[...] assignment without checking sys.modules.get(...) "
                    "or `... in sys.modules` first."
                ),
            }
        ]
    return []


def _check_hardcoded_ablation_stub(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_path: str,
) -> list[dict[str, Any]]:
    if "ablat" not in func.name.lower():
        return []

    has_call = False
    stub_returns: list[int] = []
    for node in _walk_scope_nodes(func):
        if isinstance(node, ast.Call):
            has_call = True
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
            items = _dict_items(node.value)
            if (
                "passed" in items
                and "score" in items
                and _is_false_bool(items["passed"])
                and _is_zero_number(items["score"])
            ):
                stub_returns.append(getattr(node, "lineno", func.lineno))

    if stub_returns and not has_call:
        return [
            {
                "rule": "hardcoded_ablation_stub",
                "file": rel_path,
                "line": stub_returns[0],
                "message": (
                    f"{func.name}: ablation function returns literal "
                    "{'passed': False, 'score': 0.0} without executing a subprocess or callable."
                ),
            }
        ]
    return []


def _check_hardcoded_zero_safety_metric(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        items = _dict_items(node)
        if "focus_theft_events" in items and _is_zero_number(items["focus_theft_events"]):
            # Skip unverified initializers like {"ok": False, "focus_theft_events": 0, "focus_theft_verified": False}.
            is_unverified_init = (
                ("ok" in items and _is_false_bool(items["ok"]))
                or ("focus_theft_verified" in items and _is_false_bool(items["focus_theft_verified"]))
            )
            if not is_unverified_init:
                findings.append(
                    {
                        "rule": "hardcoded_zero_safety_metric",
                        "file": rel_path,
                        "line": getattr(node, "lineno", 1),
                        "message": "Hardcoded dict literal 'focus_theft_events': 0 in non-test script.",
                    }
                )
        if "token_savings_pct" in items and _is_hundred_number(items["token_savings_pct"]):
            findings.append(
                {
                    "rule": "hardcoded_zero_safety_metric",
                    "file": rel_path,
                    "line": getattr(node, "lineno", 1),
                    "message": "Hardcoded dict literal 'token_savings_pct': 100 in non-test script.",
                }
            )
    return findings


def scan_source(source: str, rel_path: str = "<memory>") -> list[dict[str, Any]]:
    """Scan Python source text and return a list of finding dictionaries."""
    tree = ast.parse(source, filename=rel_path)
    findings: list[dict[str, Any]] = []

    findings.extend(_check_sys_modules_clobber(tree, rel_path))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            findings.extend(_check_sys_modules_clobber(node, rel_path))
            findings.extend(_check_hardcoded_ablation_stub(node, rel_path))
    findings.extend(_check_hardcoded_zero_safety_metric(tree, rel_path))

    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    return findings


def scan_repo(repo_root: Path) -> dict[str, Any]:
    """Scan ``scripts/``, ``benchmarks/``, ``fractalpus/``, and ``hooks/`` under ``repo_root``."""
    repo_root = repo_root.resolve()
    files = _iter_target_files(repo_root)
    findings: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []

    for path in files:
        rel_path = path.relative_to(repo_root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            findings.extend(scan_source(source, rel_path=rel_path))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            parse_errors.append({"file": rel_path, "error": str(exc)})

    return {
        "repo_root": str(repo_root),
        "scanned_files": len(files),
        "findings": findings,
        "finding_count": len(findings),
        "parse_errors": parse_errors,
    }


def _format_text(report: dict[str, Any]) -> str:
    findings = report["findings"]
    parse_errors = report["parse_errors"]
    if not findings and not parse_errors:
        lines = [f"OK: scanned {report['scanned_files']} files, 0 findings."]
    else:
        lines = [
            (
                f"FAIL: scanned {report['scanned_files']} files, "
                f"{len(findings)} finding(s), {len(parse_errors)} parse error(s):"
            ),
        ]
        for item in findings:
            lines.append(f"  [{item['rule']}] {item['file']}:{item['line']} - {item['message']}")
        for err in parse_errors:
            lines.append(f"  [parse_error] {err['file']} - {err['error']}")

    tdd_report = report.get("tdd_slop_guard")
    if isinstance(tdd_report, dict):
        status = "PASS" if tdd_report.get("passed", False) else "FAIL"
        n_findings = len(tdd_report.get("findings", ()))
        n_errors = len(tdd_report.get("parse_errors", ()))
        lines.append(
            f"TDD_SLOP_GUARD: {status} ({n_findings} finding(s), {n_errors} parse error(s))"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="AST static guard for anti-theater stubs and dynamic-import clobbers."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root to scan.")
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="text",
        help="Output format.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any finding or parse error is reported.",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Also run fractalpus.anti_sandbag_auditor.scan_tdd_slop_guard on tests.",
    )
    args = parser.parse_args(argv)

    tdd_report: dict[str, Any] | None = None
    if args.include_tests:
        try:
            from fractalpus.anti_sandbag_auditor import scan_tdd_slop_guard
        except ImportError as exc:
            print(
                f"ERROR: --include-tests requires fractalpus.anti_sandbag_auditor "
                f"({exc}).",
                file=sys.stderr,
            )
            return 2
        tdd_report = scan_tdd_slop_guard(Path(args.repo_root), strict=args.strict)

    report = scan_repo(Path(args.repo_root))
    if tdd_report is not None:
        report["tdd_slop_guard"] = tdd_report

    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(_format_text(report))

    if tdd_report is not None and tdd_report.get("exit_code") == 2:
        return 2
    if args.strict and (
        report["findings"]
        or report["parse_errors"]
        or (tdd_report is not None and not tdd_report.get("passed", False))
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
