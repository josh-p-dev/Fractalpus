"""Deterministic AST structural evidence extractor for concurrency hard-cap slop."""
from __future__ import annotations

import ast
from collections.abc import Mapping
import math
import re
from typing import Any
import warnings

_AST_SCAN_SENTINEL_FILENAME = "__fractalpus_ast_scan__"
_AST_SCAN_SENTINEL_PATTERN = r"^__fractalpus_ast_scan__$"
warnings.filterwarnings("ignore", category=SyntaxWarning, module=_AST_SCAN_SENTINEL_PATTERN)


def _ensure_ast_scan_sentinel_filter() -> None:
    """Keep the sentinel-only SyntaxWarning filter ahead of pytest/host prepends without affecting other modules."""
    filters = warnings.filters
    if (
        filters
        and filters[0][0] == "ignore"
        and filters[0][2] is SyntaxWarning
        and getattr(filters[0][3], "pattern", None) == _AST_SCAN_SENTINEL_PATTERN
    ):
        return
    warnings.filterwarnings("ignore", category=SyntaxWarning, module=_AST_SCAN_SENTINEL_PATTERN, append=False)


def parse_python_ast_quiet(source: str, *, filename: str = "<memory>") -> ast.Module:
    """Parse Python source with sentinel-scoped SyntaxWarning suppression (never suppresses other modules)."""
    _ = filename
    _ensure_ast_scan_sentinel_filter()
    return ast.parse(source, filename=_AST_SCAN_SENTINEL_FILENAME)

from fractalpus.auditor_cells._constants import (
    CHECK_KIND,
    DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
    DETECTOR_INVENTED_PARALLEL_CAP,
    _ANTI_SPOON_EXEMPT_RE,
)

ANTI_SPOON_EVIDENCE_KINDS: frozenset[str] = frozenset({
    "invented_step_cap",
    "invented_budget_cap",
    "invented_spend_cap",
    "invented_llm_token_cap",
    "invented_history_amnesia_slice",
    "clamp_budget_or_step_function",
    "hard_cap_constant",
    "silent_downward_clamp",
    "clamp_concurrency_function",
})

_LLM_TOKEN_CAP_NAMES: frozenset[str] = frozenset({
    "max_tokens",
    "max_output_tokens",
    "max_completion_tokens",
})

_LLM_HEALTH_PROBE_MAX_TOKENS: int = 16

_HISTORY_AMNESIA_NAMES: frozenset[str] = frozenset({
    "transcript",
    "history",
    "messages",
    "conversation",
    "chat_history",
})

_DAILY_BUDGET_USD_NAME: str = "daily_budget_usd"


_HARD_CAP_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE", "BYTES", "CHAR", "CHARS", "FRAME", "HEADER", "PAYLOAD", "BUFFER",
    "PACKET", "SIZE", "LENGTH", "LEN", "WIDTH", "HEIGHT", "DEPTH", "RETRY",
    "RETRIES", "ATTEMPT", "ATTEMPTS", "TIMEOUT", "INTERVAL", "TTL", "DELAY",
    "BACKOFF", "FILE", "FILES", "STEP", "STEPS", "LINE", "LINES", "TOKEN",
    "TOKENS", "COST", "USD", "KB", "MB", "GB", "MS", "SEC", "SECOND",
    "SECONDS", "MINUTE", "MINUTES", "HOUR", "HOURS", "DAY", "DAYS", "AGE",
    "PR", "AUDIT", "AUDITS", "RFC", "WS", "HTTP", "PORT", "VERSION", "RATIO",
    "PERCENT", "PCT", "SCORE", "THRESHOLD", "DURATION",
})

_CLAMP_FUNC_EXCLUDED_TOKENS: frozenset[str] = _HARD_CAP_EXCLUDED_TOKENS | frozenset({
    "INDEX", "IDX", "OFFSET", "PROGRESS",
})

_CLAMP_ARG_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE", "BYTES", "CHAR", "CHARS", "LENGTH", "LEN", "TIMEOUT", "INDEX",
    "IDX", "OFFSET", "SIZE", "RETRY", "RETRIES", "TTL", "DELAY", "INTERVAL",
    "FRAME", "HEADER", "SCORE", "PROGRESS", "MS", "SEC", "SECOND", "SECONDS",
    "S", "LATENCY", "TOKEN", "TOKENS", "UTILIZATION", "PENALTY",
    "TILES", "RATIO",
})

_EXACT_HARD_CAP_NAMES: frozenset[str] = frozenset({
    "MAX_TABS", "DEFAULT_MAX_TABS", "MAX_WORKERS", "MAX_CONCURRENCY",
    "MAX_AGENTS", "MAX_SUBAGENTS", "MAX_LANES", "MAX_SLOTS",
    "MAX_BROWSER_TABS", "MAX_SOURCES",
})

_HARD_CAP_SUBSTRINGS: tuple[str, ...] = (
    "HARD_CAP", "MAX_TABS", "MAX_WORKERS", "MAX_CONCUR", "MAX_PARALLEL",
)

_CLAMP_FUNC_NAME_RE = re.compile(
    r"^(?:clamp_(?:[a-z0-9_]*_)?(?:concurrency|tabs|workers|parallel[a-z0-9_]*|agents)|cap_(?:[a-z0-9_]*_)?concurrency)$"
)

_ANTI_SPOON_EXCLUDED_TOKENS: frozenset[str] = frozenset({
    "BYTE", "BYTES", "CHAR", "CHARS", "FRAME", "HEADER", "PAYLOAD", "BUFFER",
    "PACKET", "SIZE", "LENGTH", "LEN", "WIDTH", "HEIGHT", "DEPTH", "RETRY",
    "RETRIES", "ATTEMPT", "ATTEMPTS", "TIMEOUT", "INTERVAL", "TTL", "DELAY",
    "BACKOFF", "FILE", "FILES", "LINE", "LINES", "KB", "MB", "GB", "MS",
    "SEC", "SECOND", "SECONDS", "MINUTE", "MINUTES", "HOUR", "HOURS", "DAY",
    "DAYS", "AGE", "PR", "AUDIT", "AUDITS", "RFC", "WS", "HTTP", "PORT",
    "VERSION", "RATIO", "PERCENT", "PCT", "SCORE", "THRESHOLD", "DURATION",
})

_EXACT_STEP_CAP_NAMES: frozenset[str] = frozenset({
    "MAX_STEPS", "HARD_STEP_CAP", "STEP_CAP", "STEP_CEILING", "MAX_TURNS",
    "HARD_TURN_CAP", "TURN_CAP", "TURN_CEILING", "MAX_AGENT_STEPS",
    "MAX_SWARM_STEPS", "MAX_AGENT_TURNS", "MAX_SWARM_TURNS",
    "MAX_TOOL_CALLS", "MAX_ITERATIONS",
})

_EXACT_BUDGET_CAP_NAMES: frozenset[str] = frozenset({
    "HARD_BUDGET_CAP", "MAX_BUDGET_USD", "BUDGET_CEILING", "BUDGET_CAP",
    "MAX_BUDGET", "HARD_BUDGET_CEILING", "DAILY_BUDGET_CAP", "MAX_BUDGET_CAP",
})

_EXACT_SPEND_CAP_NAMES: frozenset[str] = frozenset({
    "MAX_SPEND_USD", "MAX_SPEND_CAP", "SPEND_CEILING", "DAILY_SPEND_CAP",
    "HARD_SPEND_CAP", "SPEND_CAP", "MAX_SPEND", "HARD_SPEND_CEILING",
})

_CLAMP_BUDGET_OR_STEP_FUNC_NAME_RE = re.compile(
    r"^(?:clamp|cap)_(?:[a-z0-9_]*_)?(?:steps?|turns?|budget|spend)$"
)

_EXPLICIT_ANTI_SPOON_CALLER_TOKENS: frozenset[str] = frozenset({
    "concurrency", "concurrent", "tab", "tabs", "worker", "workers",
    "parallel", "parallelism", "agent", "agents", "lane", "lanes",
    "slot", "slots", "step", "steps", "turn", "turns", "budget", "spend",
})

_CALLER_LIMIT_TOKENS: frozenset[str] = _EXPLICIT_ANTI_SPOON_CALLER_TOKENS | frozenset({
    "requested", "request", "req", "value", "val", "limit", "count", "n",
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


def _classify_anti_spoon_constant_name(name: str) -> str | None:
    """Return specific Anti-Spoon evidence kind for UPPER_CASE step/budget/spend cap constants, or None."""
    cleaned = name.strip().lstrip("_")
    if not cleaned or not cleaned.isupper():
        return None
    if _has_excluded_token(cleaned, _ANTI_SPOON_EXCLUDED_TOKENS):
        return None
    upper = cleaned
    if upper in _EXACT_STEP_CAP_NAMES or (
        upper.endswith("_STEP_CAP")
        or upper.endswith("_TURN_CAP")
        or upper.startswith("HARD_STEP_")
        or upper.startswith("HARD_TURN_")
    ):
        return "invented_step_cap"
    if upper in _EXACT_BUDGET_CAP_NAMES or (
        upper.endswith("_BUDGET_CAP")
        or upper.endswith("_BUDGET_CEILING")
        or upper.startswith("HARD_BUDGET_")
        or upper.startswith("MAX_BUDGET_")
    ):
        return "invented_budget_cap"
    if upper in _EXACT_SPEND_CAP_NAMES or (
        upper.endswith("_SPEND_CAP")
        or upper.endswith("_SPEND_CEILING")
        or upper.startswith("HARD_SPEND_")
        or upper.startswith("MAX_SPEND_")
    ):
        return "invented_spend_cap"
    return None


def _is_hard_cap_symbol_name(name: str) -> bool:
    cleaned = name.strip().lstrip("_")
    if not cleaned:
        return False
    if _classify_anti_spoon_constant_name(cleaned) is not None:
        return True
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


def _is_clamp_budget_or_step_func_name(name: str) -> bool:
    norm = name.lower().lstrip("_")
    if not norm or _has_excluded_token(norm, _ANTI_SPOON_EXCLUDED_TOKENS):
        return False
    return bool(_CLAMP_BUDGET_OR_STEP_FUNC_NAME_RE.match(norm))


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


def _is_caller_limit_arg(node: ast.AST, *, strict: bool = False) -> bool:
    if strict:
        if not isinstance(node, ast.Name):
            return False
        name = node.id
        if _is_hard_cap_symbol_name(name):
            return False
        tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(name) if tok}
        return bool(tokens & _EXPLICIT_ANTI_SPOON_CALLER_TOKENS)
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


def _is_llm_token_cap_name(name: str) -> bool:
    return name.strip().lstrip("_").lower() in _LLM_TOKEN_CAP_NAMES


def _is_daily_budget_usd_name(name: str) -> bool:
    return name.strip().lstrip("_").lower() == _DAILY_BUDGET_USD_NAME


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
        tree = parse_python_ast_quiet(source, filename=path)
    except (SyntaxError, ValueError):
        return []

    lines = source.splitlines()

    def _line_snippet(line_no: int) -> str:
        if 1 <= line_no <= len(lines):
            return lines[line_no - 1].strip()
        return ""

    def _is_line_exempt(line_no: int) -> bool:
        if 1 <= line_no <= len(lines) and _ANTI_SPOON_EXEMPT_RE.search(lines[line_no - 1]):
            return True
        if line_no >= 2 and line_no - 1 <= len(lines):
            prev = lines[line_no - 2].strip()
            if prev.startswith("#") and _ANTI_SPOON_EXEMPT_RE.search(prev):
                return True
        return False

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

    def _emit(
        kind: str,
        symbol: str,
        value: int | float | None,
        node: ast.AST,
        *,
        detector: str = DETECTOR_INVENTED_PARALLEL_CAP,
    ) -> None:
        line_no = int(getattr(node, "lineno", 1))
        if _is_line_exempt(line_no):
            return
        col_no = int(getattr(node, "col_offset", 0))
        evidence.append({
            "detector": detector,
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
            is_clamp_conc = _is_clamp_concurrency_func_name(node.name)
            is_clamp_anti_spoon = _is_clamp_budget_or_step_func_name(node.name)
            is_clamp = is_clamp_conc or is_clamp_anti_spoon
            if is_clamp_conc and _func_has_static_upper_clamp(node):
                _emit("clamp_concurrency_function", node.name, None, node)
            elif is_clamp_anti_spoon and _func_has_static_upper_clamp(node):
                _emit("clamp_budget_or_step_function", node.name, None, node)
            for child in ast.iter_child_nodes(node):
                _visit(child, in_clamp_func=is_clamp)
            return

        if isinstance(node, ast.Assign):
            val = _positive_finite_number(node.value)
            if val is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        if _is_llm_token_cap_name(target.id):
                            if val > _LLM_HEALTH_PROBE_MAX_TOKENS:
                                _emit(
                                    "invented_llm_token_cap",
                                    target.id,
                                    val,
                                    node,
                                    detector=DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
                                )
                        elif _is_daily_budget_usd_name(target.id):
                            _emit("invented_budget_cap", target.id, val, node)
                        else:
                            anti_spoon_kind = _classify_anti_spoon_constant_name(target.id)
                            if anti_spoon_kind is not None:
                                _emit(anti_spoon_kind, target.id, val, node)
                            elif _is_hard_cap_constant_name(target.id):
                                _emit("hard_cap_constant", target.id, val, node)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = _positive_finite_number(node.value)
            if val is not None and isinstance(node.target, ast.Name):
                if _is_llm_token_cap_name(node.target.id):
                    if val > _LLM_HEALTH_PROBE_MAX_TOKENS:
                        _emit(
                            "invented_llm_token_cap",
                            node.target.id,
                            val,
                            node,
                            detector=DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
                        )
                elif _is_daily_budget_usd_name(node.target.id):
                    _emit("invented_budget_cap", node.target.id, val, node)
                else:
                    anti_spoon_kind = _classify_anti_spoon_constant_name(node.target.id)
                    if anti_spoon_kind is not None:
                        _emit(anti_spoon_kind, node.target.id, val, node)
                    elif _is_hard_cap_constant_name(node.target.id):
                        _emit("hard_cap_constant", node.target.id, val, node)
        elif isinstance(node, ast.Dict):
            for key_node, val_node in zip(node.keys, node.values):
                if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                    key_str = key_node.value
                    val = _positive_finite_number(val_node)
                    if val is None:
                        continue
                    if _is_llm_token_cap_name(key_str) and val > _LLM_HEALTH_PROBE_MAX_TOKENS:
                        _emit(
                            "invented_llm_token_cap",
                            key_str,
                            val,
                            key_node,
                            detector=DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
                        )
                    elif _is_daily_budget_usd_name(key_str):
                        _emit("invented_budget_cap", key_str, val, key_node)
        elif isinstance(node, ast.Subscript):
            if (
                isinstance(node.slice, ast.Slice)
                and node.slice.upper is None
                and isinstance(node.slice.lower, ast.UnaryOp)
                and isinstance(node.slice.lower.op, ast.USub)
            ):
                n_val = _positive_finite_number(node.slice.lower.operand)
                if n_val is not None:
                    base_sym: str | None = None
                    if isinstance(node.value, ast.Name):
                        base_sym = node.value.id
                    elif isinstance(node.value, ast.Attribute):
                        base_sym = node.value.attr
                    if base_sym is not None and base_sym.lower() in _HISTORY_AMNESIA_NAMES:
                        _emit(
                            "invented_history_amnesia_slice",
                            f"{base_sym}[-{n_val}:]",
                            n_val,
                            node,
                            detector=DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
                        )
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg is None:
                    continue
                val = _positive_finite_number(kw.value)
                if val is None:
                    continue
                if _is_llm_token_cap_name(kw.arg) and val > _LLM_HEALTH_PROBE_MAX_TOKENS:
                    _emit(
                        "invented_llm_token_cap",
                        kw.arg,
                        val,
                        kw,
                        detector=DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
                    )
                elif _is_daily_budget_usd_name(kw.arg):
                    _emit("invented_budget_cap", kw.arg, val, kw)
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "min"
                and len(node.args) >= 2
                and not any(_contains_len_call(arg) for arg in node.args)
                and not any(_arg_has_excluded_non_concurrency_name(arg) for arg in node.args)
            ):
                cap_candidates: list[tuple[int, bool]] = []
                for idx, arg in enumerate(node.args):
                    is_cap_name = (
                        isinstance(arg, ast.Name) and _is_hard_cap_symbol_name(arg.id)
                    ) or (
                        isinstance(arg, ast.Attribute) and _is_hard_cap_symbol_name(arg.attr)
                    )
                    pos_lit = _positive_finite_number(arg)
                    if is_cap_name:
                        cap_candidates.append((idx, False))
                    elif pos_lit is not None:
                        if in_clamp_func:
                            cap_candidates.append((idx, False))
                        elif isinstance(pos_lit, int):
                            cap_candidates.append((idx, True))
                matched_cap_idx: int | None = None
                for cap_idx, require_strict_caller in cap_candidates:
                    if any(
                        other_idx != cap_idx and _is_caller_limit_arg(other_arg, strict=require_strict_caller)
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
