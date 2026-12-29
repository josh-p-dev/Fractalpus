"""Cellular CLI command: ``fractalpus verify-falsify`` (Adversarial falsification & antibody gate)."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Sequence

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

_WIN32_RESERVED_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$",
    re.IGNORECASE,
)

_IO_FUNC_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "Path",
        "PurePath",
        "PurePosixPath",
        "PureWindowsPath",
        "WindowsPath",
        "PosixPath",
    }
)

_OS_PATH_FUNC_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "remove",
        "unlink",
        "mkdir",
        "makedirs",
    }
)

_MOCK_CTORS: frozenset[str] = frozenset({"Mock", "MagicMock"})
_FAIL_SEVERITIES: frozenset[str] = frozenset({"P0", "P1"})


def _normalize_rel_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _discover_files(
    *,
    repo_root: Path,
    diff_base: str,
    explicit_paths: Sequence[str] | None,
) -> list[Path]:
    if explicit_paths:
        resolved: list[Path] = []
        seen: set[Path] = set()
        for raw in explicit_paths:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = repo_root / candidate
            if candidate.is_file():
                key = candidate.resolve()
                if key not in seen:
                    seen.add(key)
                    resolved.append(candidate)
        return resolved

    def _run_git_diff(ref: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=ACMR", ref],
            capture_output=True,
            text=True,
            check=False,
            **headless_subprocess_kwargs(),
        )

    proc = _run_git_diff(diff_base)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        detail = f": {stderr}" if stderr else ""
        raise ValueError(f"git diff failed for --diff-base {diff_base!r}{detail}")

    files: list[Path] = []
    seen_resolved: set[Path] = set()
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if not rel:
            continue
        full = repo_root / rel
        if full.is_file():
            key = full.resolve()
            if key not in seen_resolved:
                seen_resolved.add(key)
                files.append(full)
    return files


def _is_io_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in _IO_FUNC_NAMES
    if isinstance(func, ast.Attribute):
        if func.attr in _IO_FUNC_NAMES:
            return True
        owner = func.value
        if isinstance(owner, ast.Name) and owner.id == "os" and func.attr in _OS_PATH_FUNC_NAMES:
            return True
        if isinstance(owner, ast.Name) and owner.id == "shutil":
            return True
        if func.attr == "join":
            if isinstance(owner, ast.Attribute) and owner.attr == "path":
                return True
            if isinstance(owner, ast.Name) and owner.id == "path":
                return True
    return False


def _check_win32_path_literal(raw: str) -> str | None:
    if not raw:
        return None
    segments = [seg for seg in re.split(r"[\\/]+", raw) if seg]
    for seg in segments:
        if seg == "..":
            return f"Raw parent traversal segment '..' in path literal {raw!r}"
        if _WIN32_RESERVED_RE.match(seg):
            return f"Win32 reserved device name {seg!r} in path literal {raw!r}"
        if seg not in {".", ".."} and seg.endswith("."):
            return f"Trailing-dot Win32 adversarial path segment {seg!r} in {raw!r}"
    return None


def _probe_win32_adversarial_paths(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_io_call(node):
            arg_nodes: list[ast.AST] = list(node.args) + [kw.value for kw in node.keywords]
            for arg in arg_nodes:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    reason = _check_win32_path_literal(arg.value)
                    if reason is not None:
                        findings.append(
                            {
                                "probe": "win32_adversarial_path",
                                "rule_id": "probe:win32_adversarial_path",
                                "severity": "P1",
                                "file_path": rel_path,
                                "line_number": getattr(arg, "lineno", getattr(node, "lineno", 1)),
                                "message": reason,
                            }
                        )
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            for operand in (node.left, node.right):
                if isinstance(operand, ast.Constant) and isinstance(operand.value, str):
                    reason = _check_win32_path_literal(operand.value)
                    if reason is not None:
                        findings.append(
                            {
                                "probe": "win32_adversarial_path",
                                "rule_id": "probe:win32_adversarial_path",
                                "severity": "P1",
                                "file_path": rel_path,
                                "line_number": getattr(operand, "lineno", getattr(node, "lineno", 1)),
                                "message": reason,
                            }
                        )
    return findings


def _float_special_kind(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    if not (isinstance(node.func, ast.Name) and node.func.id == "float"):
        return None
    if len(node.args) != 1 or node.keywords:
        return None
    arg = node.args[0]
    if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
        return None
    token = arg.value.strip().lower()
    if token in {"nan", "+nan", "-nan"}:
        return "nan"
    if token in {"inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
        return "inf"
    return None


def _collect_scope_guards(scope: ast.AST) -> tuple[set[str], set[str]]:
    """Return (guarded_for_nan, guarded_for_inf) variable names in this scope."""
    guarded_nan: set[str] = set()
    guarded_inf: set[str] = set()

    def _walk_no_nested_funcs(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(child, ast.Call):
                func = child.func
                name: str | None = None
                if isinstance(func, ast.Name):
                    name = func.id
                elif isinstance(func, ast.Attribute):
                    name = func.attr
                if name in {"isfinite", "isnan", "isinf"}:
                    arg_names = {
                        n.id
                        for arg in child.args
                        for n in ast.walk(arg)
                        if isinstance(n, ast.Name)
                    }
                    if name == "isfinite":
                        guarded_nan.update(arg_names)
                        guarded_inf.update(arg_names)
                    elif name == "isnan":
                        guarded_nan.update(arg_names)
                    elif name == "isinf":
                        guarded_inf.update(arg_names)
            _walk_no_nested_funcs(child)

    _walk_no_nested_funcs(scope)
    return guarded_nan, guarded_inf


def _probe_nan_inf_numeric_guards(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def _visit_scope(
        scope: ast.AST,
        guarded_nan: set[str],
        guarded_inf: set[str],
        assigned_targets: set[str] | None = None,
    ) -> None:
        for child in ast.iter_child_nodes(scope):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_nan, fn_inf = _collect_scope_guards(child)
                _visit_scope(child, fn_nan, fn_inf)
                continue

            if isinstance(child, ast.Assign):
                targets = {
                    t.id for t in child.targets if isinstance(t, ast.Name)
                }
                _visit_scope(child, guarded_nan, guarded_inf, targets)
                continue

            if isinstance(child, ast.AnnAssign):
                targets = {child.target.id} if isinstance(child.target, ast.Name) else set()
                _visit_scope(child, guarded_nan, guarded_inf, targets)
                continue

            if isinstance(child, ast.Compare):
                has_eq_op = any(isinstance(op, (ast.Eq, ast.NotEq)) for op in child.ops)
                if has_eq_op:
                    operands = [child.left, *child.comparators]
                    if any(_float_special_kind(op) == "nan" for op in operands):
                        findings.append(
                            {
                                "probe": "nan_inf_numeric_guard",
                                "rule_id": "probe:nan_inf_numeric_guard",
                                "severity": "P1",
                                "file_path": rel_path,
                                "line_number": getattr(child, "lineno", 1),
                                "message": (
                                    "Broken NaN equality comparison (use math.isnan() instead of ==/!= float('nan'))."
                                ),
                            }
                        )

            if isinstance(child, ast.BinOp):
                left_kind = _float_special_kind(child.left)
                right_kind = _float_special_kind(child.right)
                special = left_kind or right_kind
                if special is not None:
                    relevant_vars: set[str] = set(assigned_targets or ())
                    if left_kind is None:
                        relevant_vars.update(
                            n.id for n in ast.walk(child.left) if isinstance(n, ast.Name)
                        )
                    if right_kind is None:
                        relevant_vars.update(
                            n.id for n in ast.walk(child.right) if isinstance(n, ast.Name)
                        )
                    valid_guards = guarded_inf if special == "inf" else guarded_nan
                    if not (relevant_vars & valid_guards):
                        guard_hint = (
                            "math.isfinite/math.isinf" if special == "inf" else "math.isfinite/math.isnan"
                        )
                        findings.append(
                            {
                                "probe": "nan_inf_numeric_guard",
                                "rule_id": "probe:nan_inf_numeric_guard",
                                "severity": "P1",
                                "file_path": rel_path,
                                "line_number": getattr(child, "lineno", 1),
                                "message": (
                                    f"Unguarded float('{special}') arithmetic without {guard_hint} guard."
                                ),
                            }
                        )

            _visit_scope(child, guarded_nan, guarded_inf, assigned_targets)

    mod_nan, mod_inf = _collect_scope_guards(tree)
    _visit_scope(tree, mod_nan, mod_inf)
    return findings


def _is_test_file(path: Path) -> bool:
    name = path.name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_mock_ctor_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in _MOCK_CTORS
    if isinstance(func, ast.Attribute):
        return func.attr in _MOCK_CTORS
    return False


def _root_name(node: ast.AST) -> str | None:
    cur = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _probe_null_work_mock_tautology(tree: ast.AST, rel_path: str, path: Path) -> list[dict[str, Any]]:
    if not _is_test_file(path):
        return []

    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue

        body = list(node.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]

        if not body or all(
            isinstance(stmt, ast.Pass)
            or (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value is Ellipsis
            )
            for stmt in body
        ):
            findings.append(
                {
                    "probe": "null_work_mock_tautology",
                    "rule_id": "probe:null_work_mock_tautology",
                    "severity": "P1",
                    "file_path": rel_path,
                    "line_number": getattr(node, "lineno", 1),
                    "message": f"Null-work test function '{node.name}' has an empty/pass-only body.",
                }
            )
            continue

        mock_vars: set[str] = set()
        configured_return_value: set[str] = set()
        for top_stmt in body:
            for stmt in ast.walk(top_stmt):
                if isinstance(stmt, ast.Assign) and _is_mock_ctor_call(stmt.value):
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            mock_vars.add(target.id)
                            if isinstance(stmt.value, ast.Call) and any(
                                kw.arg == "return_value" for kw in stmt.value.keywords
                            ):
                                configured_return_value.add(target.id)
                elif isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        if isinstance(target, ast.Attribute) and target.attr == "return_value":
                            owner = _root_name(target.value)
                            if owner in mock_vars:
                                configured_return_value.add(owner)

        if not configured_return_value:
            continue

        has_non_mock_call = False
        has_mock_assertion = False
        for top_stmt in body:
            for sub in ast.walk(top_stmt):
                if isinstance(sub, ast.Call):
                    if _is_mock_ctor_call(sub):
                        continue
                    owner = _root_name(sub.func)
                    if owner in mock_vars:
                        if isinstance(sub.func, ast.Attribute) and sub.func.attr.startswith("assert_"):
                            has_mock_assertion = True
                        continue
                    has_non_mock_call = True
                elif isinstance(sub, ast.Assert):
                    names_in_assert = {
                        n.id for n in ast.walk(sub.test) if isinstance(n, ast.Name)
                    }
                    if names_in_assert & configured_return_value:
                        has_mock_assertion = True

        if has_mock_assertion and not has_non_mock_call:
            findings.append(
                {
                    "probe": "null_work_mock_tautology",
                    "rule_id": "probe:null_work_mock_tautology",
                    "severity": "P1",
                    "file_path": rel_path,
                    "line_number": getattr(node, "lineno", 1),
                    "message": (
                        f"Mock tautology in '{node.name}': asserts on configured Mock.return_value "
                        "without exercising any non-mock target."
                    ),
                }
            )

    return findings


def run_counterfactual_probes(
    files: Sequence[str | Path],
    *,
    repo_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Run fast deterministic AST counterfactual/boundary probes on Python files."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    results: list[dict[str, Any]] = []

    for item in files:
        path = Path(item)
        if not path.is_absolute():
            path = root / path
        if not path.is_file() or path.suffix != ".py":
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(path))
        except SyntaxError:
            continue

        rel_path = _normalize_rel_path(path, root)
        results.extend(_probe_win32_adversarial_paths(tree, rel_path))
        results.extend(_probe_nan_inf_numeric_guards(tree, rel_path))
        results.extend(_probe_null_work_mock_tautology(tree, rel_path, path))

    return results


def _resolve_optional_path(raw: str | None, repo_root: Path) -> Path | None:
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute() or p.exists():
        return p
    return repo_root / p


def _is_blocking_finding(item: dict[str, Any]) -> bool:
    sev = str(item.get("severity", "P1")).upper()
    return sev in _FAIL_SEVERITIES


def _emit_error(message: str, *, json_out: bool, start: float) -> int:
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    payload: dict[str, Any] = {
        "status": "fail",
        "passed": False,
        "error": message,
        "elapsed_ms": elapsed_ms,
        "files_scanned": [],
        "active_antibodies": 0,
        "expired_antibodies_skipped": 0,
        "compiled_antibodies": [],
        "findings": [],
        "probe_results": [],
    }
    if json_out:
        print(json.dumps(payload, indent=2))
    else:
        print(f"verify-falsify error: {message}", file=sys.stderr)
    return 1


def cmd_verify_falsify(args: argparse.Namespace) -> int:
    start = time.perf_counter()
    json_out = bool(getattr(args, "json_out", False))
    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    diff_base = getattr(args, "diff_base", "origin/main") or "origin/main"
    explicit_paths = getattr(args, "paths", None)

    try:
        files = _discover_files(
            repo_root=repo_root,
            diff_base=diff_base,
            explicit_paths=explicit_paths,
        )
    except ValueError as exc:
        return _emit_error(str(exc), json_out=json_out, start=start)

    files_scanned = [_normalize_rel_path(p, repo_root) for p in files]

    compile_graveyard = bool(getattr(args, "compile_graveyard", False))
    raw_graveyard = getattr(args, "graveyard_path", None)
    raw_findings = getattr(args, "findings_json", None)

    graveyard_path: Path | None = _resolve_optional_path(raw_graveyard, repo_root)
    if graveyard_path is None and compile_graveyard:
        graveyard_path = repo_root / ".ops" / "graveyard.jsonl"
    findings_path: Path | None = _resolve_optional_path(raw_findings, repo_root)

    if findings_path is not None and not findings_path.is_file():
        return _emit_error(
            f"Findings file not found: {findings_path}",
            json_out=json_out,
            start=start,
        )

    from fractalpus.graveyard_cells.astra_antibody_compiler import (
        build_decision_telemetry,
        compile_antibodies,
        emit_verify_falsify_telemetry,
        evaluate_antibodies,
    )

    active_antibodies = 0
    expired_antibodies_skipped = 0
    compiled_antibodies: list[dict[str, Any]] = []
    antibody_findings: list[dict[str, Any]] = []

    if compile_graveyard or graveyard_path is not None or findings_path is not None:
        try:
            compilation = compile_antibodies(
                graveyard_path=graveyard_path,
                astra_findings=findings_path,
            )
        except FileNotFoundError as exc:
            return _emit_error(str(exc), json_out=json_out, start=start)

        evaluation = evaluate_antibodies(
            files,
            compilation.active_rules,
            repo_root=repo_root,
        )
        active_antibodies = len(compilation.active_rules)
        expired_antibodies_skipped = (
            int(compilation.expired_rules_skipped)
            + int(evaluation.get("expired_rules_skipped", 0))
        )
        compiled_antibodies = [
            {
                "rule_id": rule.rule_id,
                "source": rule.source,
                "severity": rule.severity,
                "kind": rule.kind,
                "expires_at": rule.expires_at,
                "ttl_waves": rule.ttl_waves,
                "file_globs": list(rule.file_globs),
                "exclude_files": list(rule.exclude_files),
                "reason": rule.reason,
            }
            for rule in compilation.active_rules
        ]
        antibody_findings = list(evaluation.get("findings", []))

    probe_results = run_counterfactual_probes(files, repo_root=repo_root)

    blocking_count = sum(1 for f in antibody_findings if _is_blocking_finding(f)) + sum(
        1 for p in probe_results if _is_blocking_finding(p)
    )
    passed = blocking_count == 0
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)

    decision_contract, decision_effect = build_decision_telemetry(
        passed=passed,
        files_scanned=files_scanned,
        active_antibodies=active_antibodies,
        expired_antibodies_skipped=expired_antibodies_skipped,
        findings_count=len(antibody_findings),
        probe_findings_count=len(probe_results),
        elapsed_ms=elapsed_ms,
    )
    emit_verify_falsify_telemetry(
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        repo_root=repo_root,
    )

    payload: dict[str, Any] = {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "elapsed_ms": elapsed_ms,
        "files_scanned": files_scanned,
        "active_antibodies": active_antibodies,
        "expired_antibodies_skipped": expired_antibodies_skipped,
        "compiled_antibodies": compiled_antibodies,
        "findings": antibody_findings,
        "probe_results": probe_results,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }

    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"verify-falsify status={payload['status']} passed={passed} "
            f"files={len(files_scanned)} antibodies={active_antibodies} "
            f"findings={len(antibody_findings)} probes={len(probe_results)} "
            f"elapsed_ms={elapsed_ms}"
        )
        for item in antibody_findings:
            print(
                f"  [ANTIBODY {item.get('severity', 'P1')}] "
                f"{item.get('file_path')}:{item.get('line_number')} "
                f"{item.get('rule_id')}: {item.get('message')}"
            )
        for item in probe_results:
            print(
                f"  [PROBE {item.get('severity', 'P1')}] "
                f"{item.get('file_path')}:{item.get('line_number')} "
                f"{item.get('probe')}: {item.get('message')}"
            )

    return 0 if passed else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "verify-falsify",
        help="Run compiled graveyard/Astra antibodies and counterfactual boundary probes.",
    )
    p.add_argument(
        "--diff-base",
        default="origin/main",
        help="Git diff base ref to discover changed files in --repo-root.",
    )
    p.add_argument(
        "--compile-graveyard",
        action="store_true",
        help="Compile .ops/graveyard.jsonl scars (+ optional --findings-json) into AntibodyRuleV1 checks.",
    )
    p.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit machine-readable JSON verdict.",
    )
    p.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path.",
    )
    p.add_argument(
        "--graveyard-path",
        default=None,
        help="Override .ops/graveyard.jsonl path.",
    )
    p.add_argument(
        "--findings-json",
        default=None,
        help="Optional path to Astra findings JSON/JSONL/Markdown file.",
    )
    p.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="Explicit file override for fast targeted runs.",
    )
    p.set_defaults(func=cmd_verify_falsify)
    return p


COMMAND_SPEC = CommandSpec(
    name="verify-falsify",
    help="Run compiled graveyard/Astra antibodies and counterfactual boundary probes.",
    register_parser=register_parser,
    handler=cmd_verify_falsify,
    group="verification",
)
