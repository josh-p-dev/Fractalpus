"""Guard that docs-only PRs disable pip caching in actions/setup-python."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

try:
    import yaml
except ModuleNotFoundError:
    yaml = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _gha_truthy(value: Any) -> bool:
    """Evaluate GitHub Actions truthiness semantics."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value != ""
    return bool(value)


def _eval_gha_node(node: ast.AST, context: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id not in context:
            raise KeyError(f"Unknown GHA context variable: {node.id}")
        return context[node.id]
    if isinstance(node, ast.Attribute):
        base = _eval_gha_node(node.value, context)
        if not isinstance(base, dict) or node.attr not in base:
            raise KeyError(f"Unknown GHA attribute: {node.attr}")
        return base[node.attr]
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1 or len(node.comparators) != 1:
            raise ValueError("Chained comparisons are not supported")
        left = _eval_gha_node(node.left, context)
        right = _eval_gha_node(node.comparators[0], context)
        op = node.ops[0]
        if isinstance(op, ast.Eq):
            return left == right
        if isinstance(op, ast.NotEq):
            return left != right
        raise ValueError(f"Unsupported comparison operator: {type(op).__name__}")
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for value_node in node.values:
                result = _eval_gha_node(value_node, context)
                if not _gha_truthy(result):
                    return result
            return result
        if isinstance(node.op, ast.Or):
            result = False
            for value_node in node.values:
                result = _eval_gha_node(value_node, context)
                if _gha_truthy(result):
                    return result
            return result
        raise ValueError(f"Unsupported boolean operator: {type(node.op).__name__}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not _gha_truthy(_eval_gha_node(node.operand, context))
    raise ValueError(f"Unsupported AST node: {type(node).__name__}")


def eval_gha_expression(expr: str, *, event_name: str, ci_path: str) -> Any:
    """Safely evaluate a GitHub Actions `${{ ... }}` expression via Python AST."""
    match = re.fullmatch(r"\s*\$\{\{\s*(.+?)\s*\}\}\s*", expr)
    if not match:
        return expr
    inner = match.group(1)
    # Translate GHA logical operators to Python equivalents for AST parsing.
    py_expr = inner.replace("&&", " and ").replace("||", " or ")
    tree = ast.parse(py_expr, mode="eval")
    context = {
        "github": {"event_name": event_name},
        "steps": {"scope": {"outputs": {"ci_path": ci_path}}},
    }
    return _eval_gha_node(tree.body, context)


def _unquote_yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_fast_gate_steps_stdlib(text: str) -> list[dict[str, Any]]:
    """Minimal stdlib parser for `jobs.fast-gate.steps` when PyYAML is absent."""
    lines = text.splitlines()
    n = len(lines)
    i = 0

    def _indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    # Locate top-level `jobs:` -> `fast-gate:` -> `steps:`
    in_jobs = False
    jobs_indent = -1
    in_fast_gate = False
    fast_gate_indent = -1
    steps_indent = -1
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        i += 1
        if not stripped or stripped.startswith("#"):
            continue
        ind = _indent(raw)
        if not in_jobs:
            if stripped == "jobs:":
                in_jobs = True
                jobs_indent = ind
            continue
        if ind <= jobs_indent:
            break
        if not in_fast_gate:
            if stripped == "fast-gate:":
                in_fast_gate = True
                fast_gate_indent = ind
            continue
        if ind <= fast_gate_indent:
            break
        if stripped == "steps:":
            steps_indent = ind
            break

    if steps_indent < 0:
        raise KeyError("Could not locate jobs.fast-gate.steps in ci.yml")

    steps: list[dict[str, Any]] = []
    current_step: dict[str, Any] | None = None
    item_indent = -1

    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        ind = _indent(raw)
        if ind <= steps_indent:
            break

        if stripped.startswith("- ") and (item_indent < 0 or ind == item_indent):
            item_indent = ind
            current_step = {}
            steps.append(current_step)
            rest = stripped[2:].strip()
            key_indent = ind + 2
            i += 1
            if ":" in rest:
                k, v = rest.split(":", 1)
                current_step[k.strip()] = _unquote_yaml_scalar(v)
            continue

        if current_step is None:
            i += 1
            continue

        key_indent = ind
        if ":" not in stripped:
            i += 1
            continue
        k, v = stripped.split(":", 1)
        key = k.strip()
        val = v.strip()
        i += 1

        if val in ("|", "|-", "|+", ">", ">-", ">+"):
            block_lines: list[str] = []
            block_indent: int | None = None
            while i < n:
                braw = lines[i]
                bstripped = braw.strip()
                if not bstripped:
                    block_lines.append("")
                    i += 1
                    continue
                bind = _indent(braw)
                if bind <= key_indent:
                    break
                if block_indent is None:
                    block_indent = bind
                block_lines.append(braw[block_indent:])
                i += 1
            current_step[key] = "\n".join(block_lines).rstrip("\n")
        elif val == "":
            nested: dict[str, str] = {}
            while i < n:
                nraw = lines[i]
                nstripped = nraw.strip()
                if not nstripped or nstripped.startswith("#"):
                    i += 1
                    continue
                nind = _indent(nraw)
                if nind <= key_indent:
                    break
                if ":" in nstripped:
                    nk, nv = nstripped.split(":", 1)
                    nested[nk.strip()] = _unquote_yaml_scalar(nv)
                i += 1
            current_step[key] = nested
        else:
            current_step[key] = _unquote_yaml_scalar(val)

    return steps


def _load_fast_gate_steps() -> list[dict[str, Any]]:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    if yaml is not None:
        workflow = yaml.safe_load(text)
        return workflow["jobs"]["fast-gate"]["steps"]
    return _parse_fast_gate_steps_stdlib(text)


def test_scope_step_runs_before_setup_python_with_python3() -> None:
    steps = _load_fast_gate_steps()
    scope_idx = next(
        i for i, step in enumerate(steps) if step.get("id") == "scope"
    )
    setup_python_idx = next(
        i
        for i, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    )

    assert scope_idx < setup_python_idx, (
        "Classify PR scope (id: scope) must run before actions/setup-python "
        "so docs-only PRs can disable pip caching."
    )

    scope_run = str(steps[scope_idx].get("run", ""))
    assert "python3 -B scripts/ci_router.py" in scope_run, (
        "Classify PR scope runs before actions/setup-python and must invoke python3."
    )


def test_setup_python_cache_expression_disables_cache_on_docs_only_pr() -> None:
    steps = _load_fast_gate_steps()
    setup_python = next(
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    )
    cache_expr = str(setup_python.get("with", {}).get("cache", ""))
    assert cache_expr.startswith("${{") and cache_expr.endswith("}}"), (
        f"Expected dynamic GHA expression for setup-python cache, got: {cache_expr!r}"
    )

    assert (
        eval_gha_expression(cache_expr, event_name="pull_request", ci_path="docs_only")
        == ""
    )
    assert (
        eval_gha_expression(cache_expr, event_name="pull_request", ci_path="code")
        == "pip"
    )
    assert eval_gha_expression(cache_expr, event_name="push", ci_path="") == "pip"
