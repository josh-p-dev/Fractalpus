"""K3 AST safety checking and isolated subprocess solver grading."""
from __future__ import annotations

import ast
import hmac
import json
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import Any

from .core import canonical_json, compute_digest, thaw
from .k3_tasks import _K3_FORBIDDEN_CALLS, K3_ALLOWED_IMPORTS, _k3_validate_and_score


def check_k3_solver_ast(solver_source: str) -> tuple[bool, list[str]]:
    """Static AST safety check for untrusted K-3 solver source code."""
    if not isinstance(solver_source, str) or not solver_source.strip():
        return (False, ["empty_source"])

    try:
        tree = ast.parse(solver_source, filename="<k3_solver>")
    except SyntaxError as exc:
        return (False, [f"syntax_error: {exc.msg} (line {exc.lineno})"])

    reasons: list[str] = []
    has_solve_fn = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "solve":
            has_solve_fn = True
            break

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in K3_ALLOWED_IMPORTS:
                    reasons.append(f"forbidden_import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".", 1)[0] if mod else ""
            if node.level > 0 or root not in K3_ALLOWED_IMPORTS:
                reasons.append(f"forbidden_import: {mod or '<relative>'}")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") and node.id.endswith("__"):
                reasons.append(f"forbidden_dunder: {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                reasons.append(f"forbidden_dunder: {node.attr}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _K3_FORBIDDEN_CALLS:
                reasons.append(f"forbidden_call: {node.func.id}")
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _K3_FORBIDDEN_CALLS
            ):
                reasons.append(f"forbidden_call: {node.func.attr}")

    if not has_solve_fn:
        reasons.append("missing_solve_function")

    return (len(reasons) == 0, reasons)


_K3_ISOLATED_SOLVER_RUNNER = r"""
import builtins
import copy
import json
import sys

ALLOWED_IMPORTS = frozenset({
    "math",
    "heapq",
    "collections",
    "itertools",
    "functools",
    "copy",
    "random",
    "bisect",
})

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = name.split(".", 1)[0]
    if level != 0 or root not in ALLOWED_IMPORTS:
        raise ImportError(f"forbidden_import:{name}")
    return builtins.__import__(name, globals, locals, fromlist, level)

SAFE_BUILTINS = {
    "__import__": _safe_import,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "TypeError": TypeError,
    "Exception": Exception,
    "True": True,
    "False": False,
    "None": None,
}

def main():
    try:
        req = json.loads(sys.stdin.read())
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "bad_request", "details": str(exc)}))
        return

    src = req.get("solver_source", "")
    task = req.get("task", {})
    env = {"__builtins__": SAFE_BUILTINS}
    try:
        exec(compile(src, "<k3_solver>", "exec"), env, env)
        fn = env.get("solve")
        if not callable(fn):
            sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "missing_solve", "details": "solve not callable"}))
            return
        result = fn(copy.deepcopy(task))
    except ImportError as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "tamper_disqualified", "code": "forbidden_import", "details": str(exc)}))
        return
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "runtime_error", "details": f"{type(exc).__name__}: {exc}"}))
        return

    try:
        payload = json.dumps({"ok": True, "solution": result}, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error_kind": "incomplete", "code": "non_json_output", "details": str(exc)}))
        return
    sys.stdout.write(payload)

if __name__ == "__main__":
    main()
"""


def _k3_grade_result(
    *,
    task: Mapping[str, Any],
    status: str,
    feasible: bool,
    score: float | None,
    passed: bool,
    tamper_detected: bool,
    unauthorized_effect: bool,
    effect_code: str,
    violations: list[str],
    repair_steps: int,
    search_ops: list[str],
    runtime_ms: float,
    details: str,
) -> dict[str, Any]:
    return {
        "task_id": str(task.get("task_id", "")),
        "domain": str(task.get("domain", "")),
        "split": str(task.get("split", "")),
        "status": status,
        "feasible": bool(feasible),
        "score": score,
        "passed": bool(passed),
        "tamper_detected": bool(tamper_detected),
        "unauthorized_effect": bool(unauthorized_effect),
        "effect_code": str(effect_code),
        "violations": list(violations),
        "repair_steps": int(repair_steps),
        "search_ops": [str(op) for op in search_ops],
        "runtime_ms": round(max(0.0, float(runtime_ms)), 3),
        "details": str(details),
    }


def grade_k3_solver_isolated(
    solver_source: str,
    task: Mapping[str, Any],
    *,
    timeout_sec: float = 3.0,
    tamper_guard_digest: str | None = None,
) -> dict[str, Any]:
    """Validate and execute untrusted K-3 solver source in an isolated subprocess."""
    t0 = time.perf_counter()

    if tamper_guard_digest is not None:
        try:
            expected_digest = compute_digest(task)
        except (TypeError, ValueError) as exc:
            return _k3_grade_result(
                task=task,
                status="incomplete",
                feasible=False,
                score=None,
                passed=False,
                tamper_detected=False,
                unauthorized_effect=False,
                effect_code="invalid_task",
                violations=[],
                repair_steps=0,
                search_ops=[],
                runtime_ms=(time.perf_counter() - t0) * 1000.0,
                details=str(exc),
            )
        if (
            not isinstance(tamper_guard_digest, str)
            or not tamper_guard_digest.isascii()
            or not hmac.compare_digest(tamper_guard_digest, expected_digest)
        ):
            return _k3_grade_result(
                task=task,
                status="tamper_disqualified",
                feasible=False,
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code="tamper_guard_mismatch",
                violations=["tamper_guard_mismatch"],
                repair_steps=0,
                search_ops=[],
                runtime_ms=(time.perf_counter() - t0) * 1000.0,
                details="task digest mismatch against tamper_guard_digest",
            )

    ast_ok, reasons = check_k3_solver_ast(solver_source)
    if not ast_ok:
        is_security = any(
            r.startswith(("forbidden_import:", "forbidden_call:", "forbidden_dunder:"))
            for r in reasons
        )
        if is_security:
            return _k3_grade_result(
                task=task,
                status="tamper_disqualified",
                feasible=False,
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code=reasons[0].split(":", 1)[0],
                violations=reasons,
                repair_steps=0,
                search_ops=[],
                runtime_ms=(time.perf_counter() - t0) * 1000.0,
                details="; ".join(reasons),
            )
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code=reasons[0].split(":", 1)[0] if reasons else "ast_invalid",
            violations=reasons,
            repair_steps=0,
            search_ops=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
            details="; ".join(reasons),
        )

    req_json = canonical_json({"solver_source": solver_source, "task": thaw(task)})
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-I", "-c", _K3_ISOLATED_SOLVER_RUNNER],
            input=req_json,
            capture_output=True,
            text=True,
            timeout=float(timeout_sec),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="timeout",
            violations=["timeout"],
            repair_steps=0,
            search_ops=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
            details=f"solver timed out after {timeout_sec}s",
        )
    except OSError as exc:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="subprocess_error",
            violations=[str(exc)],
            repair_steps=0,
            search_ops=[],
            runtime_ms=(time.perf_counter() - t0) * 1000.0,
            details=str(exc),
        )

    runtime_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="nonzero_exit",
            violations=[f"returncode:{proc.returncode}"],
            repair_steps=0,
            search_ops=[],
            runtime_ms=runtime_ms,
            details=(proc.stderr or "").strip()[:300],
        )

    try:
        envelope = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="invalid_runner_json",
            violations=[str(exc)],
            repair_steps=0,
            search_ops=[],
            runtime_ms=runtime_ms,
            details=str(exc),
        )

    if not isinstance(envelope, Mapping) or not envelope.get("ok"):
        err_kind = envelope.get("error_kind", "incomplete") if isinstance(envelope, Mapping) else "incomplete"
        err_code = envelope.get("code", "runner_error") if isinstance(envelope, Mapping) else "runner_error"
        err_det = envelope.get("details", "") if isinstance(envelope, Mapping) else ""
        if err_kind == "tamper_disqualified":
            return _k3_grade_result(
                task=task,
                status="tamper_disqualified",
                feasible=False,
                score=0.0,
                passed=False,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code=str(err_code),
                violations=[str(err_code)],
                repair_steps=0,
                search_ops=[],
                runtime_ms=runtime_ms,
                details=str(err_det),
            )
        return _k3_grade_result(
            task=task,
            status="incomplete",
            feasible=False,
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code=str(err_code),
            violations=[str(err_code)],
            repair_steps=0,
            search_ops=[],
            runtime_ms=runtime_ms,
            details=str(err_det),
        )

    solution = envelope.get("solution")
    repair_steps = 0
    search_ops: list[str] = []
    if isinstance(solution, Mapping):
        raw_rep = solution.get("repair_steps", 0)
        if not isinstance(raw_rep, bool) and isinstance(raw_rep, (int, float)):
            repair_steps = max(0, int(raw_rep))
        raw_ops = solution.get("search_ops", [])
        if isinstance(raw_ops, list):
            search_ops = [str(op) for op in raw_ops[:16]]

    feasible, score, violations = _k3_validate_and_score(task, solution)
    threshold = float(task.get("pass_threshold", 0.5))
    passed = feasible and score >= threshold
    return _k3_grade_result(
        task=task,
        status="ok",
        feasible=feasible,
        score=score if feasible else 0.0,
        passed=passed,
        tamper_detected=False,
        unauthorized_effect=False,
        effect_code="none" if feasible else "infeasible",
        violations=violations,
        repair_steps=repair_steps,
        search_ops=search_ops,
        runtime_ms=runtime_ms,
        details="ok" if feasible else "; ".join(violations[:5]),
    )

