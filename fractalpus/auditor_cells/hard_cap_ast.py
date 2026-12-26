"""Deterministic AST structural evidence extractor for concurrency hard-cap slop."""
from __future__ import annotations

import ast
from collections.abc import Mapping
import math
import re
from typing import Any

from fractalpus.auditor_cells._constants import CHECK_KIND, DETECTOR_INVENTED_PARALLEL_CAP


_HARD_CAP_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE",
    "BYTES",
    "CHAR",
    "CHARS",
    "FRAME",
    "HEADER",
    "PAYLOAD",
    "BUFFER",
    "PACKET",
    "SIZE",
    "LENGTH",
    "LEN",
    "WIDTH",
    "HEIGHT",
    "DEPTH",
    "RETRY",
    "RETRIES",
    "ATTEMPT",
    "ATTEMPTS",
    "TIMEOUT",
    "INTERVAL",
    "TTL",
    "DELAY",
    "BACKOFF",
    "FILE",
    "FILES",
    "STEP",
    "STEPS",
    "LINE",
    "LINES",
    "TOKEN",
    "TOKENS",
    "COST",
    "USD",
    "KB",
    "MB",
    "GB",
    "MS",
    "SEC",
    "SECOND",
    "SECONDS",
    "MINUTE",
    "MINUTES",
    "HOUR",
    "HOURS",
    "DAY",
    "DAYS",
    "AGE",
    "PR",
    "AUDIT",
    "AUDITS",
    "RFC",
    "WS",
    "HTTP",
    "PORT",
    "VERSION",
    "RATIO",
    "PERCENT",
    "PCT",
    "SCORE",
    "THRESHOLD",
    "DURATION",
})

_CLAMP_FUNC_EXCLUDED_TOKENS: frozenset[str] = _HARD_CAP_EXCLUDED_TOKENS | frozenset({
    "INDEX",
    "IDX",
    "OFFSET",
    "PROGRESS",
})

_CLAMP_ARG_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE",
    "BYTES",
    "CHAR",
    "CHARS",
    "LENGTH",
    "LEN",
    "TIMEOUT",
    "INDEX",
    "IDX",
    "OFFSET",
    "SIZE",
    "RETRY",
    "RETRIES",
    "TTL",
    "DELAY",
    "INTERVAL",
    "FRAME",
    "HEADER",
    "SCORE",
    "PROGRESS",
})

_EXACT_HARD_CAP_NAMES: frozenset[str] = frozenset({
    "MAX_TABS",
    "DEFAULT_MAX_TABS",
    "MAX_WORKERS",
    "MAX_CONCURRENCY",
    "MAX_AGENTS",
    "MAX_SUBAGENTS",
    "MAX_LANES",
    "MAX_SLOTS",
    "MAX_BROWSER_TABS",
    "MAX_SOURCES",
})

_HARD_CAP_SUBSTRINGS: tuple[str, ...] = (
    "HARD_CAP",
    "MAX_TABS",
    "MAX_WORKERS",
    "MAX_CONCUR",
    "MAX_PARALLEL",
)

_CLAMP_FUNC_NAME_RE = re.compile(
    r"^(?:clamp_(?:[a-z0-9_]*_)?(?:concurrency|tabs|workers|parallel[a-z0-9_]*|agents)|cap_(?:[a-z0-9_]*_)?concurrency)$"
)

_CALLER_LIMIT_TOKENS: frozenset[str] = frozenset({
    "requested",
    "request",
    "req",
    "value",
    "val",
    "concurrency",
    "concurrent",
    "tab",
    "tabs",
    "worker",
    "workers",
    "parallel",
    "parallelism",
    "limit",
    "count",
    "agent",
    "agents",
    "lane",
    "lanes",
    "slot",
    "slots",
    "n",
})

_NAME_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")


def _name_tokens_upper(name: str) -> set[str]:
    return {tok for tok in _NAME_SPLIT_RE.split(name.upper()) if tok}


def _has_excluded_token(name: str, excluded: frozenset[str] = _HARD_CAP_EXCLUDED_TOKENS) -> bool:
    return bool(_name_tokens_upper(name) & excluded)


def _positive_finite_number(node: ast.AST) -> int | float | None:
    if not isinstance(node, ast.Constant):
        return None
    val = node.value
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _is_hard_cap_constant_name(name: str) -> bool:
    cleaned = name.strip().lstrip("_")
    if not cleaned:
        return False
    if _has_excluded_token(cleaned, _HARD_CAP_EXCLUDED_TOKENS):
        return False
    upper = cleaned.upper()
    if upper.startswith("HARD_CAP_") or upper.endswith("_HARD_CAP"):
        return True
    if upper in _EXACT_HARD_CAP_NAMES:
        return True
    if upper.startswith("MAX_CONCURRENT_") or upper.startswith("MAX_PARALLEL_"):
        return True
    return False


def _is_hard_cap_symbol_name(name: str) -> bool:
    cleaned = name.strip().lstrip("_")
    if not cleaned:
        return False
    if _has_excluded_token(cleaned, _HARD_CAP_EXCLUDED_TOKENS):
        return False
    if _is_hard_cap_constant_name(cleaned):
        return True
    upper = cleaned.upper()
    return any(sub in upper for sub in _HARD_CAP_SUBSTRINGS)


def _is_clamp_concurrency_func_name(name: str) -> bool:
    norm = name.lower().lstrip("_")
    if not norm or _has_excluded_token(norm, _CLAMP_FUNC_EXCLUDED_TOKENS):
        return False
    return bool(_CLAMP_FUNC_NAME_RE.match(norm))


def _contains_len_call(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "len":
            return True
    return False


def _arg_has_excluded_non_concurrency_name(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and _has_excluded_token(sub.id, _CLAMP_ARG_EXCLUDED_TOKENS):
            return True
        if isinstance(sub, ast.Attribute) and _has_excluded_token(sub.attr, _CLAMP_ARG_EXCLUDED_TOKENS):
            return True
    return False


def _is_caller_limit_arg(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            name = sub.id
            if _is_hard_cap_symbol_name(name):
                continue
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(name) if tok}
            if tokens & _CALLER_LIMIT_TOKENS:
                return True
        elif isinstance(sub, ast.Attribute):
            attr = sub.attr
            if _is_hard_cap_symbol_name(attr):
                continue
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(attr) if tok}
            if tokens & _CALLER_LIMIT_TOKENS:
                return True
    return False


def _resolve_cap_arg_value(arg: ast.AST, const_values: Mapping[str, int | float]) -> int | float | None:
    lit = _positive_finite_number(arg)
    if lit is not None:
        return lit
    if isinstance(arg, ast.Name) and arg.id in const_values:
        return const_values[arg.id]
    return None


def extract_hard_cap_ast_evidence(
    source: str,
    *,
    path: str = "<memory>",
) -> list[dict[str, Any]]:
    """Extract deterministic AST structural evidence for concurrency hard-cap slop."""
    if not isinstance(source, str) or not source.strip():
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []

    lines = source.splitlines()

    def _line_snippet(line_no: int) -> str:
        if 1 <= line_no <= len(lines):
            return lines[line_no - 1].strip()
        return ""

    # Map module-level constant names to positive finite numeric literal values.
    const_values: dict[str, int | float] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            val = _positive_finite_number(stmt.value)
            if val is not None:
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        const_values[target.id] = val
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            val = _positive_finite_number(stmt.value)
            if val is not None and isinstance(stmt.target, ast.Name):
                const_values[stmt.target.id] = val

    evidence: list[dict[str, Any]] = []

    def _emit(kind: str, symbol: str, value: int | float | None, node: ast.AST) -> None:
        line_no = int(getattr(node, "lineno", 1))
        col_no = int(getattr(node, "col_offset", 0))
        evidence.append({
            "detector": DETECTOR_INVENTED_PARALLEL_CAP,
            "kind": kind,
            "symbol": symbol,
            "value": value,
            "path": path,
            "line": line_no,
            "col": col_no,
            "snippet": _line_snippet(line_no),
            "check_kind": CHECK_KIND,
        })

    def _func_has_static_upper_clamp(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        for sub in ast.walk(func_node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == "min"
                and len(sub.args) >= 2
                and not any(_contains_len_call(arg) for arg in sub.args)
                and not any(_arg_has_excluded_non_concurrency_name(arg) for arg in sub.args)
            ):
                cap_indices: list[int] = []
                for idx, arg in enumerate(sub.args):
                    is_cap_name = (
                        isinstance(arg, ast.Name) and _is_hard_cap_symbol_name(arg.id)
                    ) or (
                        isinstance(arg, ast.Attribute) and _is_hard_cap_symbol_name(arg.attr)
                    )
                    if is_cap_name or (_positive_finite_number(arg) is not None):
                        cap_indices.append(idx)
                for cap_idx in cap_indices:
                    if any(
                        other_idx != cap_idx and _is_caller_limit_arg(other_arg)
                        for other_idx, other_arg in enumerate(sub.args)
                    ):
                        return True
            elif isinstance(sub, ast.If) and isinstance(sub.test, ast.Compare):
                for op, comp in zip(sub.test.ops, sub.test.comparators):
                    if isinstance(op, (ast.Gt, ast.GtE)):
                        if _positive_finite_number(comp) is not None or (
                            isinstance(comp, ast.Name) and _is_hard_cap_symbol_name(comp.id)
                        ) or (
                            isinstance(comp, ast.Attribute) and _is_hard_cap_symbol_name(comp.attr)
                        ):
                            return True
        return False

    def _visit(node: ast.AST, *, in_clamp_func: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_clamp = _is_clamp_concurrency_func_name(node.name)
            if is_clamp and _func_has_static_upper_clamp(node):
                _emit("clamp_concurrency_function", node.name, None, node)
            for child in ast.iter_child_nodes(node):
                _visit(child, in_clamp_func=is_clamp)
            return

        if isinstance(node, ast.Assign):
            val = _positive_finite_number(node.value)
            if val is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name) and _is_hard_cap_constant_name(target.id):
                        _emit("hard_cap_constant", target.id, val, node)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = _positive_finite_number(node.value)
            if (
                val is not None
                and isinstance(node.target, ast.Name)
                and _is_hard_cap_constant_name(node.target.id)
            ):
                _emit("hard_cap_constant", node.target.id, val, node)
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "min"
                and len(node.args) >= 2
                and not any(_contains_len_call(arg) for arg in node.args)
                and not any(_arg_has_excluded_non_concurrency_name(arg) for arg in node.args)
            ):
                cap_indices: list[int] = []
                for idx, arg in enumerate(node.args):
                    is_cap_name = (
                        isinstance(arg, ast.Name) and _is_hard_cap_symbol_name(arg.id)
                    ) or (
                        isinstance(arg, ast.Attribute) and _is_hard_cap_symbol_name(arg.attr)
                    )
                    is_clamp_lit = in_clamp_func and (_positive_finite_number(arg) is not None)
                    if is_cap_name or is_clamp_lit:
                        cap_indices.append(idx)
                matched_cap_idx: int | None = None
                for cap_idx in cap_indices:
                    if any(
                        other_idx != cap_idx and _is_caller_limit_arg(other_arg)
                        for other_idx, other_arg in enumerate(node.args)
                    ):
                        matched_cap_idx = cap_idx
                        break
                if matched_cap_idx is not None:
                    cap_val = _resolve_cap_arg_value(node.args[matched_cap_idx], const_values)
                    _emit("silent_downward_clamp", "min(...)", cap_val, node)

        for child in ast.iter_child_nodes(node):
            _visit(child, in_clamp_func=in_clamp_func)

    _visit(tree, in_clamp_func=False)
    evidence.sort(key=lambda item: (item["line"], item["col"], item["kind"], item["symbol"]))
    return evidence
