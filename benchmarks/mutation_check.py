#!/usr/bin/env python3
"""Deterministic single-mutation check gate for Fractalpus.

Applies a literal find/replace mutation to a target file, runs a test command
before (baseline) and after (mutated), and verifies that the test suite kills
the mutation (exits non-zero). Original file bytes are always restored in a
``try/finally`` block and verified by SHA-256.

Stdlib-only. Cross-platform (Windows and POSIX).
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import importlib.util as _importlib_util
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 60.0

_COMPARE_OP_FLIPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.GtE: ast.Lt,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

_BOOL_OP_FLIPS: dict[type[ast.boolop], type[ast.boolop]] = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}

_BIN_OP_FLIPS: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.FloorDiv,
    ast.FloorDiv: ast.Mult,
}

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module("summary_emitter", base_dir=Path(__file__).resolve().parent.parent / "scripts")
emit_summary = _se_mod.emit_summary


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Best-effort cross-platform process-tree kill."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            proc.kill()


def _run_cmd(
    cmd: str,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    popen_kwargs: dict[str, Any] = {
        "shell": True,
        "cwd": str(cwd) if cwd else None,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=timeout,
            output=stdout,
            stderr=stderr,
        )
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    """Return a deep copy of `tree` with module/class/function docstrings removed."""
    tree = copy.deepcopy(tree)
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
    return tree


def _ast_equivalent_ignoring_comments_and_docstrings(
    original_src: str, mutated_src: str
) -> bool:
    """Return True if both sources parse to identical ASTs ignoring comments/docstrings."""
    try:
        orig_tree = ast.parse(original_src)
        mut_tree = ast.parse(mutated_src)
    except SyntaxError:
        return False
    return ast.dump(
        _strip_docstrings(orig_tree), include_attributes=False
    ) == ast.dump(_strip_docstrings(mut_tree), include_attributes=False)


def _check_syntax(source: str) -> tuple[bool, str | None]:
    """Validate Python source syntax without executing it."""
    try:
        ast.parse(source)
        return True, None
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc.msg} (line {exc.lineno})"


def _node_path_get(tree: ast.AST, path: tuple[Any, ...]) -> ast.AST:
    cur: Any = tree
    for step in path:
        if isinstance(step, tuple):
            attr, idx = step
            cur = getattr(cur, attr)[idx]
        else:
            cur = getattr(cur, step)
    return cur


def _iter_nodes_with_paths(
    node: ast.AST, path: tuple[Any, ...] = ()
) -> list[tuple[tuple[Any, ...], ast.AST]]:
    results = [(path, node)]
    for field, value in ast.iter_fields(node):
        if isinstance(value, ast.AST):
            results.extend(_iter_nodes_with_paths(value, path + (field,)))
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                if isinstance(item, ast.AST):
                    results.extend(
                        _iter_nodes_with_paths(item, path + ((field, idx),))
                    )
    return results


def generate_ast_mutants(source: str) -> list[dict[str, Any]]:
    """Generate structurally distinct, syntax-valid AST fault mutants."""
    orig_tree = ast.parse(source)
    orig_dump = ast.dump(_strip_docstrings(orig_tree), include_attributes=False)
    mutants: list[dict[str, Any]] = []
    seen_sources: set[str] = set()

    def _emit_mutant(
        kind: str, lineno: int, description: str, mutated_tree: ast.AST
    ) -> None:
        ast.fix_missing_locations(mutated_tree)
        try:
            mutated_src = ast.unparse(mutated_tree)
            parsed = ast.parse(mutated_src)
        except Exception:
            return
        if mutated_src in seen_sources:
            return
        if (
            ast.dump(_strip_docstrings(parsed), include_attributes=False)
            == orig_dump
        ):
            return
        seen_sources.add(mutated_src)
        mutants.append(
            {
                "id": f"{kind}_L{lineno}_{len(mutants) + 1}",
                "kind": kind,
                "lineno": lineno,
                "description": description,
                "source": mutated_src,
            }
        )

    for path, node in _iter_nodes_with_paths(orig_tree):
        lineno = getattr(node, "lineno", 0)
        if isinstance(node, ast.Compare):
            for idx, op in enumerate(node.ops):
                flip = _COMPARE_OP_FLIPS.get(type(op))
                if flip is not None:
                    tree_copy = copy.deepcopy(orig_tree)
                    target = _node_path_get(tree_copy, path)
                    assert isinstance(target, ast.Compare)
                    target.ops[idx] = flip()
                    _emit_mutant(
                        "comparison",
                        lineno,
                        f"{type(op).__name__} -> {flip.__name__}",
                        tree_copy,
                    )
        elif isinstance(node, ast.BoolOp):
            flip = _BOOL_OP_FLIPS.get(type(node.op))
            if flip is not None:
                tree_copy = copy.deepcopy(orig_tree)
                target = _node_path_get(tree_copy, path)
                assert isinstance(target, ast.BoolOp)
                target.op = flip()
                _emit_mutant(
                    "boolop",
                    lineno,
                    f"{type(node.op).__name__} -> {flip.__name__}",
                    tree_copy,
                )
        elif isinstance(node, ast.Constant) and type(node.value) is bool:
            tree_copy = copy.deepcopy(orig_tree)
            target = _node_path_get(tree_copy, path)
            assert isinstance(target, ast.Constant)
            target.value = not node.value
            _emit_mutant(
                "bool_const",
                lineno,
                f"{node.value} -> {not node.value}",
                tree_copy,
            )
        elif isinstance(node, ast.BinOp):
            flip = _BIN_OP_FLIPS.get(type(node.op))
            if flip is not None:
                tree_copy = copy.deepcopy(orig_tree)
                target = _node_path_get(tree_copy, path)
                assert isinstance(target, ast.BinOp)
                target.op = flip()
                _emit_mutant(
                    "arithmetic",
                    lineno,
                    f"{type(node.op).__name__} -> {flip.__name__}",
                    tree_copy,
                )
        elif isinstance(node, ast.Return) and node.value is not None:
            if not (
                isinstance(node.value, ast.Constant)
                and node.value.value is None
            ):
                tree_copy = copy.deepcopy(orig_tree)
                target = _node_path_get(tree_copy, path)
                assert isinstance(target, ast.Return)
                target.value = ast.Constant(value=None)
                _emit_mutant(
                    "return",
                    lineno,
                    "return expr -> return None",
                    tree_copy,
                )
            if not (
                isinstance(node.value, ast.UnaryOp)
                and isinstance(node.value.op, ast.Not)
            ):
                tree_copy = copy.deepcopy(orig_tree)
                target = _node_path_get(tree_copy, path)
                assert isinstance(target, ast.Return)
                assert target.value is not None
                target.value = ast.UnaryOp(op=ast.Not(), operand=target.value)
                _emit_mutant(
                    "return",
                    lineno,
                    "return expr -> return not expr",
                    tree_copy,
                )
        elif isinstance(node, ast.If):
            tree_copy = copy.deepcopy(orig_tree)
            target = _node_path_get(tree_copy, path)
            assert isinstance(target, ast.If)
            target.test = ast.UnaryOp(op=ast.Not(), operand=target.test)
            _emit_mutant(
                "branch",
                lineno,
                "if cond -> if not (cond)",
                tree_copy,
            )

    return mutants


def _emit(payload: dict[str, Any], as_json: bool, summary: bool = False) -> None:
    if summary:
        summary_payload: dict[str, Any] = {
            "status": payload.get("status", "unknown"),
            "file": payload.get("file"),
            "killed": payload.get("killed"),
            "survived": payload.get("survived"),
            "restored": payload.get("restored"),
            "baseline_rc": payload.get("baseline_rc"),
            "mutated_rc": payload.get("mutated_rc"),
        }
        if payload.get("error"):
            summary_payload["error"] = payload["error"]
        if as_json:
            emit_summary(summary_payload)
            return
        file_val = (
            Path(str(summary_payload["file"])).name
            if summary_payload["file"]
            else None
        )
        parts = [
            f"[mutation_check] status={summary_payload['status']}",
            f"file={file_val}",
            f"killed={summary_payload['killed']}",
            f"survived={summary_payload['survived']}",
            f"restored={summary_payload['restored']}",
            f"baseline_rc={summary_payload['baseline_rc']}",
            f"mutated_rc={summary_payload['mutated_rc']}",
        ]
        if "error" in summary_payload:
            parts.append(f"error={summary_payload['error']}")
        print(" ".join(parts))
        return
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    status = payload.get("status", "unknown")
    print(f"[mutation_check] status={status}")
    print(
        f"  file={payload.get('file')} "
        f"killed={payload.get('killed')} survived={payload.get('survived')} "
        f"restored={payload.get('restored')}"
    )
    print(
        f"  baseline_rc={payload.get('baseline_rc')} "
        f"mutated_rc={payload.get('mutated_rc')}"
    )
    print(
        f"  sha256_before={payload.get('sha256_before')} "
        f"sha256_after={payload.get('sha256_after')}"
    )
    if payload.get("error"):
        print(f"  error={payload['error']}")
    if payload.get("message"):
        print(f"  message={payload['message']}")


def run_mutation_check(
    target_file: Path,
    find_text: str,
    replace_text: str,
    cmd: str,
    *,
    replace_all: bool = False,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    """Run a single literal find/replace mutation check with AST & syntax guards.

    By default, only the first occurrence of ``find_text`` is replaced.
    Set ``replace_all=True`` to replace every occurrence.

    Returns ``(exit_code, receipt_dict)``.
    """
    resolved = target_file.resolve()
    result: dict[str, Any] = {
        "file": str(resolved),
        "killed": False,
        "survived": False,
        "baseline_rc": None,
        "mutated_rc": None,
        "sha256_before": None,
        "sha256_after": None,
        "restored": False,
        "replace_all": bool(replace_all),
        "occurrences_found": 0,
        "status": "error",
    }

    if not resolved.is_file():
        result["error"] = f"Target file does not exist: {resolved}"
        return 2, result

    if not find_text:
        result["error"] = "--find must be a non-empty literal string."
        return 2, result

    original_bytes = resolved.read_bytes()
    sha_before = _sha256_bytes(original_bytes)
    result["sha256_before"] = sha_before

    try:
        original_text = original_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["error"] = f"Target file is not valid UTF-8: {exc}"
        return 2, result

    occurrences = original_text.count(find_text)
    result["occurrences_found"] = occurrences

    # 1. Verify pattern exists before running anything destructive.
    if occurrences == 0:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "pattern_not_found"
        result["error"] = "Mutation pattern (--find) not found in target file."
        return 2, result

    # 2. Construct mutation and reject invalid-syntax or comment/docstring no-ops.
    if replace_all:
        mutated_text = original_text.replace(find_text, replace_text)
    else:
        mutated_text = original_text.replace(find_text, replace_text, 1)

    if mutated_text == original_text:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "no_op_mutation"
        result["error"] = "Mutation produced no change in target file."
        return 2, result

    if resolved.suffix == ".py":
        valid_syntax, syntax_err = _check_syntax(mutated_text)
        if not valid_syntax:
            result["sha256_after"] = sha_before
            result["restored"] = True
            result["status"] = "invalid_syntax"
            result["killed"] = False
            result["survived"] = False
            result["error"] = (
                f"Mutated code has invalid syntax (NOT counted as killed): {syntax_err}"
            )
            return 2, result

        if _ast_equivalent_ignoring_comments_and_docstrings(
            original_text, mutated_text
        ):
            result["sha256_after"] = sha_before
            result["restored"] = True
            result["status"] = "equivalent_mutant"
            result["killed"] = False
            result["survived"] = False
            result["error"] = (
                "Mutation only changes comments/docstrings "
                "(AST-equivalent mutant skipped)."
            )
            return 2, result

    # 3. Run baseline test command; must exit 0.
    try:
        baseline = _run_cmd(cmd, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "timeout"
        result["killed"] = False
        result["survived"] = False
        result["error"] = (
            f"Baseline test command timed out after {timeout}s (process tree killed)."
        )
        return 2, result

    result["baseline_rc"] = baseline.returncode
    if baseline.returncode != 0:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "baseline_failed"
        result["error"] = (
            f"Baseline test command failed with exit code {baseline.returncode}; "
            "aborting without mutating target file."
        )
        return 2, result

    # 4. Apply mutation and run mutated test command inside try/finally.
    timed_out = False
    mutated: subprocess.CompletedProcess[str] | None = None
    try:
        resolved.write_bytes(mutated_text.encode("utf-8"))
        try:
            mutated = _run_cmd(cmd, cwd=cwd, timeout=timeout)
            result["mutated_rc"] = mutated.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
    finally:
        resolved.write_bytes(original_bytes)
        sha_after = _sha256_bytes(resolved.read_bytes())
        result["sha256_after"] = sha_after
        result["restored"] = sha_after == sha_before

    if not result["restored"]:
        result["status"] = "restore_failed"
        result["error"] = (
            "CRITICAL: Restored file SHA-256 does not match original SHA-256."
        )
        return 3, result

    if timed_out:
        result["killed"] = False
        result["survived"] = False
        result["status"] = "timeout"
        result["error"] = (
            f"Mutated test command timed out after {timeout}s (process tree killed)."
        )
        return 2, result

    assert mutated is not None
    if mutated.returncode != 0:
        result["killed"] = True
        result["survived"] = False
        result["status"] = "killed"
        result["message"] = (
            f"Mutation KILLED (mutated test exited {mutated.returncode})."
        )
        return 0, result

    result["killed"] = False
    result["survived"] = True
    result["status"] = "survived"
    result["message"] = (
        "ANTI-SILENT-FALLBACK FAILURE: Mutation SURVIVED "
        "(mutated test still exited 0)."
    )
    return 1, result


def run_ast_mutation_suite(
    target_file: Path,
    cmd: str,
    *,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_mutants: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run AST fault mutants against a target Python file and report results."""
    resolved = target_file.resolve()
    result: dict[str, Any] = {
        "file": str(resolved),
        "killed": False,
        "survived": False,
        "baseline_rc": None,
        "mutated_rc": None,
        "sha256_before": None,
        "sha256_after": None,
        "restored": False,
        "mode": "ast",
        "total_mutants": 0,
        "killed_count": 0,
        "survived_count": 0,
        "invalid_syntax_count": 0,
        "timeout_count": 0,
        "mutants": [],
        "status": "error",
    }

    if not resolved.is_file():
        result["error"] = f"Target file does not exist: {resolved}"
        return 2, result

    original_bytes = resolved.read_bytes()
    sha_before = _sha256_bytes(original_bytes)
    result["sha256_before"] = sha_before

    try:
        original_text = original_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["error"] = f"Target file is not valid UTF-8: {exc}"
        return 2, result

    valid, syntax_err = _check_syntax(original_text)
    if not valid:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "invalid_syntax"
        result["error"] = f"Target file has invalid syntax: {syntax_err}"
        return 2, result

    mutants = generate_ast_mutants(original_text)
    if max_mutants is not None and max_mutants > 0:
        mutants = mutants[:max_mutants]
    result["total_mutants"] = len(mutants)

    if not mutants:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "no_mutants"
        result["error"] = "No structurally distinct AST mutants generated."
        return 2, result

    try:
        baseline = _run_cmd(cmd, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "timeout"
        result["error"] = (
            f"Baseline test command timed out after {timeout}s (process tree killed)."
        )
        return 2, result

    result["baseline_rc"] = baseline.returncode
    if baseline.returncode != 0:
        result["sha256_after"] = sha_before
        result["restored"] = True
        result["status"] = "baseline_failed"
        result["error"] = (
            f"Baseline test command failed with exit code {baseline.returncode}; "
            "aborting without mutating target file."
        )
        return 2, result

    try:
        for mutant in mutants:
            m_src = mutant["source"]
            ok, err = _check_syntax(m_src)
            if not ok:
                result["invalid_syntax_count"] += 1
                result["mutants"].append(
                    {
                        "id": mutant["id"],
                        "kind": mutant["kind"],
                        "lineno": mutant["lineno"],
                        "description": mutant["description"],
                        "status": "invalid_syntax",
                        "error": err,
                    }
                )
                continue
            resolved.write_bytes(m_src.encode("utf-8"))
            try:
                proc = _run_cmd(cmd, cwd=cwd, timeout=timeout)
                m_rc = proc.returncode
                result["mutated_rc"] = m_rc
                if m_rc != 0:
                    result["killed_count"] += 1
                    m_status = "killed"
                else:
                    result["survived_count"] += 1
                    m_status = "survived"
                result["mutants"].append(
                    {
                        "id": mutant["id"],
                        "kind": mutant["kind"],
                        "lineno": mutant["lineno"],
                        "description": mutant["description"],
                        "status": m_status,
                        "rc": m_rc,
                    }
                )
            except subprocess.TimeoutExpired:
                result["timeout_count"] += 1
                result["mutants"].append(
                    {
                        "id": mutant["id"],
                        "kind": mutant["kind"],
                        "lineno": mutant["lineno"],
                        "description": mutant["description"],
                        "status": "timeout",
                    }
                )
    finally:
        resolved.write_bytes(original_bytes)
        sha_after = _sha256_bytes(resolved.read_bytes())
        result["sha256_after"] = sha_after
        result["restored"] = sha_after == sha_before

    if not result["restored"]:
        result["status"] = "restore_failed"
        result["error"] = (
            "CRITICAL: Restored file SHA-256 does not match original SHA-256."
        )
        return 3, result

    if result["survived_count"] > 0:
        result["killed"] = False
        result["survived"] = True
        result["status"] = "survived"
        result["message"] = (
            f"{result['survived_count']}/{result['total_mutants']} AST mutants SURVIVED."
        )
        return 1, result

    result["killed"] = result["killed_count"] > 0
    result["survived"] = False
    result["status"] = "killed" if result["killed"] else "error"
    result["message"] = (
        f"Killed {result['killed_count']}/{result['total_mutants']} AST mutants "
        f"(invalid_syntax={result['invalid_syntax_count']}, "
        f"timeout={result['timeout_count']})."
    )
    return (0 if result["killed"] else 2), result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Apply a literal find/replace mutation (first occurrence by default) "
            "or AST fault mutants (--ast), run baseline and mutated test commands, "
            "and verify mutations are killed."
        )
    )
    parser.add_argument(
        "--file",
        required=True,
        help="Path to the target source file to mutate.",
    )
    parser.add_argument(
        "--ast",
        action="store_true",
        dest="ast_mode",
        help="Generate and run AST fault mutants instead of literal find/replace.",
    )
    parser.add_argument(
        "--max-mutants",
        type=int,
        default=None,
        help="Optional cap on number of AST mutants to run in --ast mode.",
    )
    parser.add_argument(
        "--find",
        default=None,
        dest="find_text",
        help="Literal string to find in the target file (required unless --ast).",
    )
    parser.add_argument(
        "--replace",
        default=None,
        dest="replace_text",
        help="Literal replacement string for the mutation (required unless --ast).",
    )
    parser.add_argument(
        "--cmd",
        required=True,
        help="Test command to run for baseline and mutated checks.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-command timeout in seconds (default: 60.0).",
    )
    parser.add_argument(
        "--replace-all",
        action="store_true",
        help="Replace all occurrences of --find (default: replace first occurrence only).",
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Optional working directory for running --cmd.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON receipt.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.ast_mode:
        rc, payload = run_ast_mutation_suite(
            target_file=Path(args.file),
            cmd=args.cmd,
            cwd=Path(args.cwd) if args.cwd else None,
            timeout=args.timeout,
            max_mutants=args.max_mutants,
        )
    else:
        if args.find_text is None or args.replace_text is None:
            parser.error("--find and --replace are required unless --ast is set.")
        rc, payload = run_mutation_check(
            target_file=Path(args.file),
            find_text=args.find_text,
            replace_text=args.replace_text,
            cmd=args.cmd,
            replace_all=args.replace_all,
            cwd=Path(args.cwd) if args.cwd else None,
            timeout=args.timeout,
        )
    _emit(payload, as_json=args.as_json, summary=args.summary)
    return rc


if __name__ == "__main__":
    sys.exit(main())
