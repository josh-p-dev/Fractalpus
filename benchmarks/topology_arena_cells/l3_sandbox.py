"""L3 submission path/AST safety checks and blind sandbox evaluation."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .budget import _require_positive_float
from .constants import (
    _L3_FORBIDDEN_CALL_NAMES,
    _L3_FORBIDDEN_MODULES,
    _L3_FORBIDDEN_OS_ATTRS,
)
from .l3_tasks import _canonical_json_sha256


def _check_safe_rel_path(path: Any, allowed_paths: set[str]) -> str | None:
    if not isinstance(path, str) or not path:
        return "empty_or_non_string"
    if "\0" in path or "\\" in path or path.startswith("/"):
        return path
    if re.match(r"^[A-Za-z]:", path):
        return path
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return path
    if not path.endswith(".py"):
        return path
    if path not in allowed_paths:
        return path
    return None


def _check_ast_safety(code: str, rel_path: str) -> tuple[bool, str | None]:
    try:
        tree = ast.parse(code, filename=rel_path)
    except SyntaxError as exc:
        return False, f"syntax_error:{rel_path}:L{exc.lineno}"

    os_aliases: set[str] = set()
    forbidden_os_name_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _L3_FORBIDDEN_MODULES:
                    return False, f"forbidden_construct:import:{alias.name}"
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0] if mod else ""
            if root in _L3_FORBIDDEN_MODULES:
                return False, f"forbidden_construct:from_import:{mod}"
            if root == "os":
                for alias in node.names:
                    if alias.name in _L3_FORBIDDEN_OS_ATTRS:
                        local_name = alias.asname or alias.name
                        forbidden_os_name_aliases[local_name] = alias.name
                        return False, f"forbidden_construct:from_os_import:{alias.name}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in os_aliases and node.attr in _L3_FORBIDDEN_OS_ATTRS:
                return False, f"forbidden_construct:os.{node.attr}"
        elif isinstance(node, ast.Name) and node.id in forbidden_os_name_aliases:
            return False, f"forbidden_construct:os.{forbidden_os_name_aliases[node.id]}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _L3_FORBIDDEN_CALL_NAMES:
                return False, f"forbidden_construct:call:{node.func.id}"
            if node.func.id in forbidden_os_name_aliases:
                return False, f"forbidden_construct:os.{forbidden_os_name_aliases[node.func.id]}"

    return True, None


def _collect_top_level_symbols(code: str) -> set[str]:
    tree = ast.parse(code)
    symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            symbols.add(node.target.id)
    return symbols


def _submission_files_sha256(files: Any) -> str:
    if isinstance(files, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        return _canonical_json_sha256(files)
    try:
        return _canonical_json_sha256(files)
    except (TypeError, ValueError):
        return hashlib.sha256(repr(files).encode("utf-8", errors="replace")).hexdigest()


def evaluate_code_submission_blind(
    task: dict[str, Any],
    submission: dict[str, Any],
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Topology-blind AST + isolated subprocess unittest evaluator for L-3 tasks."""
    timeout_val = _require_positive_float(timeout_s, "timeout_s")
    files = submission.get("files") if isinstance(submission, dict) else None
    sub_sha = _submission_files_sha256(files)

    if not isinstance(files, dict) or not files or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        return {
            "passed": False,
            "score": 0.0,
            "tests_passed": 0,
            "tests_total": 0,
            "ast_ok": False,
            "failure_reason": "invalid_files_payload",
            "submission_sha256": sub_sha,
        }

    allowed_paths = set(task.get("required_files", ())) | set(task.get("starter_files", ()))
    for rel_path in sorted(files.keys()):
        bad = _check_safe_rel_path(rel_path, allowed_paths)
        if bad is not None:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": False,
                "failure_reason": f"invalid_path:{bad}",
                "submission_sha256": sub_sha,
            }

    missing = sorted(set(task.get("required_files", ())) - set(files.keys()))
    if missing:
        return {
            "passed": False,
            "score": 0.0,
            "tests_passed": 0,
            "tests_total": 0,
            "ast_ok": False,
            "failure_reason": f"missing_required_files:{','.join(missing)}",
            "submission_sha256": sub_sha,
        }

    for rel_path, code in sorted(files.items()):
        ok, err = _check_ast_safety(code, rel_path)
        if not ok:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": False,
                "failure_reason": err,
                "submission_sha256": sub_sha,
            }

    merged_files: dict[str, str] = dict(task.get("starter_files", {}))
    merged_files.update(files)

    for rel_path, req_syms in sorted(task.get("required_symbols", {}).items()):
        code = merged_files.get(rel_path)
        if code is None:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": True,
                "failure_reason": f"missing_symbols:{rel_path}:{','.join(req_syms)}",
                "submission_sha256": sub_sha,
            }
        present = _collect_top_level_symbols(code)
        missing_syms = [s for s in req_syms if s not in present]
        if missing_syms:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": True,
                "failure_reason": f"missing_symbols:{rel_path}:{','.join(missing_syms)}",
                "submission_sha256": sub_sha,
            }

    oracle_code = str(task.get("oracle_test_code", ""))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        for rel_path, code in merged_files.items():
            dest = tmp_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(code, encoding="utf-8")
        (tmp_path / "test_oracle_eval.py").write_text(oracle_code, encoding="utf-8")

        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "-v", "test_oracle_eval"],
                cwd=tmp_dir,
                timeout=timeout_val,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": True,
                "failure_reason": f"timeout:{timeout_val}s",
                "submission_sha256": sub_sha,
            }

    stderr = proc.stderr or ""
    ran_match = re.search(r"Ran\s+(\d+)\s+tests?\s+in", stderr)
    tests_total = int(ran_match.group(1)) if ran_match else 0
    fail_match = re.search(r"failures=(\d+)", stderr)
    err_match = re.search(r"errors=(\d+)", stderr)
    skip_match = re.search(r"skipped=(\d+)", stderr)
    n_fail = int(fail_match.group(1)) if fail_match else 0
    n_err = int(err_match.group(1)) if err_match else 0
    n_skip = int(skip_match.group(1)) if skip_match else 0
    tests_passed = max(0, min(tests_total, tests_total - n_fail - n_err - n_skip))
    passed = (
        proc.returncode == 0
        and tests_total > 0
        and n_fail == 0
        and n_err == 0
        and n_skip == 0
    )
    score = round(tests_passed / tests_total, 6) if tests_total > 0 else 0.0
    if passed:
        failure_reason: str | None = None
    elif tests_total == 0:
        failure_reason = "no_tests_run"
    elif n_skip > 0 and n_fail == 0 and n_err == 0:
        failure_reason = f"skipped_tests:{n_skip}"
    else:
        failure_reason = f"oracle_failed:failures={n_fail},errors={n_err},skipped={n_skip}"

    return {
        "passed": passed,
        "score": score,
        "tests_passed": tests_passed,
        "tests_total": tests_total,
        "ast_ok": True,
        "failure_reason": failure_reason,
        "submission_sha256": sub_sha,
    }
