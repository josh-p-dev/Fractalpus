# wiring-exempt: reason=OURO04 disjoint lane owns fractalpus/crystallizer; external CLI/MCP wiring queued in post-merge integration wave expiry=2027-03-31
"""Pure stdlib AST-validated Python-to-Mojo SovereignKernelABI v1 transpiler.

Synthesizes deterministic SIMD/scalar-tail `.mojo` kernels matching the exact
slice-pair C-ABI conventions defined in ``fractalpus-mojo/sovereign_kernel.mojo``:

    (data: UnsafePointer[T], length: UInt64,
     out_ptr: UnsafePointer[T], out_len: UInt64,
     out_err: UnsafePointer[Int64], out_err_len: UInt64) -> Int32

This module emits validated kernel source blueprints and DecisionEffectV1
telemetry; it never invokes external compilers or executes untrusted code.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any

__all__ = [
    "SOVEREIGN_KERNEL_ABI_VERSION",
    "MojoTranspileResult",
    "validate_mojo_kernel_abi",
    "transpile_python_to_mojo",
]

SOVEREIGN_KERNEL_ABI_VERSION: int = 1

_SUPPORTED_SIMD_DTYPES: dict[str, str] = {
    "DType.float64": "Float64",
    "DType.float32": "Float32",
    "DType.uint8": "UInt8",
    "DType.uint64": "UInt64",
    "DType.int64": "Int64",
    "DType.int32": "Int32",
    "DType.bool": "Bool",
}

_FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "__import__",
        "open",
        "compile",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "exit",
        "quit",
    }
)

_FORBIDDEN_IMPORT_ROOTS: frozenset[str] = frozenset(
    {
        "asyncio",
        "builtins",
        "ctypes",
        "ftplib",
        "http",
        "httpx",
        "importlib",
        "io",
        "marshal",
        "mmap",
        "multiprocessing",
        "os",
        "pathlib",
        "pickle",
        "pty",
        "random",
        "requests",
        "resource",
        "secrets",
        "shutil",
        "signal",
        "smtplib",
        "socket",
        "sqlite3",
        "ssl",
        "subprocess",
        "sys",
        "tempfile",
        "threading",
        "urllib",
        "webbrowser",
    }
)

_FORBIDDEN_NAME_REFS: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "__import__",
        "subprocess",
        "socket",
        "urllib",
        "requests",
        "httpx",
        "ctypes",
        "os",
        "shutil",
    }
)

_IDENT_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_]+")
_ABI_VERSION_DECL_RE = re.compile(
    r"\balias\s+SOVEREIGN_KERNEL_ABI_VERSION\s*(?::\s*UInt32)?\s*=\s*(\d+)\b"
)
_EXPORT_C_RE = re.compile(r'@export\s*\([^)]*ABI\s*=\s*"C"[^)]*\)')
_EXPORT_C_SYMBOL_RE = re.compile(
    r'@export\s*\(\s*"([^"]+)"\s*,\s*ABI\s*=\s*"C"[^)]*\)'
)
_KERNEL_SIG_RE = re.compile(
    r'@export\s*\(\s*"([^"]+)"\s*,\s*ABI\s*=\s*"C"[^)]*\)\s*'
    r"(?:@[^\n]+\n\s*)*"
    r"fn\s+[A-Za-z_][A-Za-z0-9_]*\s*\((.*?)\)\s*(->\s*[A-Za-z_][A-Za-z0-9_]*)?\s*:",
    re.DOTALL,
)
_DATA_PTR_PARAM_RE = re.compile(r"\bdata\s*:\s*UnsafePointer\s*\[[^\]]+\]")
_LENGTH_PARAM_RE = re.compile(r"\blength\s*:\s*UInt64\b")
_OUT_PTR_PARAM_RE = re.compile(r"\bout_ptr\s*:\s*UnsafePointer\s*\[[^\]]+\]")
_OUT_LEN_PARAM_RE = re.compile(r"\bout_len\s*:\s*UInt64\b")
_SIMD_RE = re.compile(r"\bSIMD\b")
_ERR_OK_DECL_RE = re.compile(r"\balias\s+ERR_OK\s*(?::\s*Int32)?\s*=\s*0\b")
_ERR_OK_RETURN_RE = re.compile(r"\breturn\s+ERR_OK\b")
_WRITE_ERR_DEF_RE = re.compile(r"\bfn\s+_write_err\s*\(")
_WRITE_ERR_CALL_RE = re.compile(r"(?<!fn )\b_write_err\s*\(")
_OUT_ERR_PARAM_RE = re.compile(r"\bout_err\s*:\s*UnsafePointer\s*\[\s*Int64\s*\]")
_OUT_ERR_LEN_PARAM_RE = re.compile(r"\bout_err_len\s*:\s*UInt64\b")
_RET_INT32_RE = re.compile(r"->\s*Int32\b")

_BINOP_SYMBOLS: dict[type[ast.operator], str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "//",
    ast.Mod: "%",
    ast.BitOr: "|",
    ast.BitAnd: "&",
    ast.BitXor: "^",
    ast.LShift: "<<",
    ast.RShift: ">>",
}

_CMPOP_SYMBOLS: dict[type[ast.cmpop], str] = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
}

_SAFE_MOJO_KEYWORDS: frozenset[str] = frozenset(
    {
        "alias",
        "and",
        "as",
        "break",
        "continue",
        "def",
        "elif",
        "else",
        "fn",
        "for",
        "from",
        "if",
        "import",
        "in",
        "is",
        "let",
        "not",
        "or",
        "pass",
        "return",
        "struct",
        "trait",
        "var",
        "while",
    }
)


@dataclass(frozen=True)
class MojoTranspileResult:
    """Result of transpiling Python numeric/vector functions to Mojo."""

    module_name: str
    exported_symbols: tuple[str, ...]
    mojo_source: str
    source_sha256: str
    abi_version: int
    abi_valid: bool
    diagnostics: tuple[str, ...]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "module_name": self.module_name,
            "exported_symbols": list(self.exported_symbols),
            "mojo_source": self.mojo_source,
            "source_sha256": self.source_sha256,
            "abi_version": self.abi_version,
            "abi_valid": self.abi_valid,
            "diagnostics": list(self.diagnostics),
            "decision_effect": dict(self.decision_effect),
        }


def validate_mojo_kernel_abi(mojo_source: str) -> tuple[bool, tuple[str, ...]]:
    """Validate that Mojo source satisfies SovereignKernelABI v1 contracts."""
    if not isinstance(mojo_source, str) or not mojo_source.strip():
        return False, ("empty_mojo_source",)

    issues: list[str] = []

    version_match = _ABI_VERSION_DECL_RE.search(mojo_source)
    if version_match is None:
        issues.append("missing_abi_version_declaration")
    elif int(version_match.group(1)) != SOVEREIGN_KERNEL_ABI_VERSION:
        issues.append(f"unsupported_abi_version:{version_match.group(1)}")

    if _EXPORT_C_RE.search(mojo_source) is None:
        issues.append("missing_c_abi_export")

    kernel_exports = [
        sym
        for sym in _EXPORT_C_SYMBOL_RE.findall(mojo_source)
        if sym.startswith("fp_mojo_") and sym != "fp_mojo_abi_version"
    ]
    if not kernel_exports:
        issues.append("missing_kernel_c_abi_export")
    else:
        sig_by_sym: dict[str, tuple[str, str]] = {}
        for match in _KERNEL_SIG_RE.finditer(mojo_source):
            sym, params, ret_clause = match.group(1), match.group(2), match.group(3) or ""
            if sym.startswith("fp_mojo_") and sym != "fp_mojo_abi_version":
                sig_by_sym[sym] = (params, ret_clause)

        for sym in kernel_exports:
            sig = sig_by_sym.get(sym)
            if sig is None:
                issues.extend(
                    (
                        "missing_data_pointer_param",
                        "missing_length_param",
                        "missing_out_pointer_param",
                        "missing_out_len_param",
                        "missing_out_err_pointer_param",
                        "missing_out_err_len_param",
                        "missing_int32_return_type",
                    )
                )
                continue
            params, ret_clause = sig
            if _DATA_PTR_PARAM_RE.search(params) is None:
                issues.append("missing_data_pointer_param")
            if _LENGTH_PARAM_RE.search(params) is None:
                issues.append("missing_length_param")
            if _OUT_PTR_PARAM_RE.search(params) is None:
                issues.append("missing_out_pointer_param")
            if _OUT_LEN_PARAM_RE.search(params) is None:
                issues.append("missing_out_len_param")
            if _OUT_ERR_PARAM_RE.search(params) is None:
                issues.append("missing_out_err_pointer_param")
            if _OUT_ERR_LEN_PARAM_RE.search(params) is None:
                issues.append("missing_out_err_len_param")
            if _RET_INT32_RE.search(ret_clause) is None:
                issues.append("missing_int32_return_type")

    if "UnsafePointer" not in mojo_source:
        issues.append("missing_unsafe_pointer")

    if _SIMD_RE.search(mojo_source) is None:
        issues.append("missing_simd_usage")

    if _ERR_OK_DECL_RE.search(mojo_source) is None:
        issues.append("missing_err_ok_declaration")

    if _ERR_OK_RETURN_RE.search(mojo_source) is None:
        issues.append("missing_err_ok_return")

    if _WRITE_ERR_DEF_RE.search(mojo_source) is None:
        issues.append("missing_write_err_helper")

    # Exclude the helper signature itself when verifying call sites.
    body_without_def = _WRITE_ERR_DEF_RE.sub("fn __def_write_err(", mojo_source)
    if _WRITE_ERR_CALL_RE.search(body_without_def) is None:
        issues.append("missing_write_err_call")

    if _OUT_ERR_PARAM_RE.search(mojo_source) is None:
        issues.append("missing_out_err_pointer_param")

    if _OUT_ERR_LEN_PARAM_RE.search(mojo_source) is None:
        issues.append("missing_out_err_len_param")

    if _RET_INT32_RE.search(mojo_source) is None:
        issues.append("missing_int32_return_type")

    deduped = tuple(dict.fromkeys(issues))
    return (len(deduped) == 0, deduped)


def _sanitize_ident(name: str, *, fallback: str = "kernel") -> str:
    cleaned = _IDENT_SANITIZE_RE.sub("_", name).strip("_").lower()
    if not cleaned:
        cleaned = fallback
    if cleaned[0].isdigit():
        cleaned = f"k_{cleaned}"
    if cleaned in _SAFE_MOJO_KEYWORDS:
        cleaned = f"{cleaned}_fn"
    return cleaned


def _validate_ast_safety(tree: ast.AST) -> list[str]:
    """Validate that the Python AST stays within the safe deterministic subset."""
    diagnostics: list[str] = []
    forbidden_roots_in_scope: set[str] = set()
    try_star_type = getattr(ast, "TryStar", None)

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0) or 0

        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_IMPORT_ROOTS:
                    diagnostics.append(f"forbidden_import:{root}:L{lineno}")
                    forbidden_roots_in_scope.add(alias.asname or root)

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".", 1)[0] if mod else ""
            if root in _FORBIDDEN_IMPORT_ROOTS:
                diagnostics.append(f"forbidden_import:{root}:L{lineno}")
                for alias in node.names:
                    forbidden_roots_in_scope.add(alias.asname or alias.name)

        elif isinstance(node, ast.AsyncFunctionDef):
            diagnostics.append(f"forbidden_construct:async_def:L{lineno}")
        elif isinstance(node, ast.Await):
            diagnostics.append(f"forbidden_construct:await:L{lineno}")
        elif isinstance(node, ast.AsyncFor):
            diagnostics.append(f"forbidden_construct:async_for:L{lineno}")
        elif isinstance(node, ast.AsyncWith):
            diagnostics.append(f"forbidden_construct:async_with:L{lineno}")
        elif isinstance(node, ast.With):
            diagnostics.append(f"forbidden_construct:with:L{lineno}")
        elif isinstance(node, (ast.Yield, ast.YieldFrom)):
            diagnostics.append(f"forbidden_construct:yield:L{lineno}")
        elif isinstance(node, ast.Global):
            diagnostics.append(f"forbidden_construct:global:L{lineno}")
        elif isinstance(node, ast.Nonlocal):
            diagnostics.append(f"forbidden_construct:nonlocal:L{lineno}")
        elif isinstance(node, ast.Delete):
            diagnostics.append(f"forbidden_construct:delete:L{lineno}")
        elif isinstance(node, ast.Try) or (
            try_star_type is not None and isinstance(node, try_star_type)
        ):
            diagnostics.append(f"forbidden_construct:try:L{lineno}")
        elif isinstance(node, ast.Raise):
            diagnostics.append(f"forbidden_construct:raise:L{lineno}")

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname in _FORBIDDEN_CALL_NAMES:
                    diagnostics.append(f"forbidden_call:{fname}:L{lineno}")
                elif fname in forbidden_roots_in_scope:
                    diagnostics.append(f"forbidden_call:{fname}:L{lineno}")
            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if isinstance(node.func.value, ast.Name):
                    base = node.func.value.id
                    if base in _FORBIDDEN_IMPORT_ROOTS or base in forbidden_roots_in_scope:
                        diagnostics.append(f"forbidden_call:{base}.{attr}:L{lineno}")
                    elif attr in _FORBIDDEN_CALL_NAMES:
                        diagnostics.append(f"forbidden_call:{base}.{attr}:L{lineno}")
                elif attr in _FORBIDDEN_CALL_NAMES:
                    diagnostics.append(f"forbidden_call:{attr}:L{lineno}")

        elif isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAME_REFS:
            if isinstance(node.ctx, ast.Load):
                tag = f"forbidden_ref:{node.id}:L{lineno}"
                call_tag = f"forbidden_call:{node.id}:L{lineno}"
                if call_tag not in diagnostics and tag not in diagnostics:
                    diagnostics.append(tag)

    # Preserve order while removing duplicates.
    return list(dict.fromkeys(diagnostics))


def _zero_literal(simd_dtype: str, elem_type: str) -> str:
    if simd_dtype == "DType.bool":
        return "False"
    if simd_dtype in ("DType.float64", "DType.float32"):
        return f"{elem_type}(0.0)"
    return f"{elem_type}(0)"


def _format_const(value: Any, simd_dtype: str, elem_type: str, *, vector: bool) -> str:
    if isinstance(value, bool):
        lit = "True" if value else "False"
    elif isinstance(value, int):
        if simd_dtype == "DType.bool":
            lit = "True" if value != 0 else "False"
        elif simd_dtype in ("DType.float64", "DType.float32"):
            lit = f"{float(value)!r}"
        else:
            lit = str(value)
    elif isinstance(value, float):
        if simd_dtype == "DType.bool":
            lit = "True" if value != 0.0 else "False"
        elif simd_dtype in ("DType.float64", "DType.float32"):
            lit = repr(value)
        else:
            lit = str(int(value))
    else:
        lit = "False" if simd_dtype == "DType.bool" else "0"

    if vector:
        return f"SIMD[{simd_dtype}, SIMD_WIDTH]({lit})"
    return f"{elem_type}({lit})"


def _lower_expr(
    node: ast.AST | None,
    *,
    elem_var: str | None,
    data_param: str | None,
    extra_params: dict[str, str],
    simd_dtype: str,
    elem_type: str,
    vector: bool,
) -> str:
    """Lower a numeric/boolean Python AST expression into Mojo syntax."""
    if node is None:
        return _format_const(0, simd_dtype, elem_type, vector=vector)

    if isinstance(node, ast.Constant):
        return _format_const(node.value, simd_dtype, elem_type, vector=vector)

    if isinstance(node, ast.Name):
        if elem_var is not None and node.id == elem_var:
            return "chunk" if vector else "x"
        if data_param is not None and node.id == data_param:
            return "chunk" if vector else "x"
        if node.id in extra_params:
            local = extra_params[node.id]
            return f"SIMD[{simd_dtype}, SIMD_WIDTH]({local})" if vector else local
        return _format_const(0, simd_dtype, elem_type, vector=vector)

    if isinstance(node, ast.Subscript):
        # Treat data[i] as current element inside vector/scalar loops.
        if (
            data_param is not None
            and isinstance(node.value, ast.Name)
            and node.value.id == data_param
        ):
            return "chunk" if vector else "x"
        return _format_const(0, simd_dtype, elem_type, vector=vector)

    if isinstance(node, ast.UnaryOp):
        operand = _lower_expr(
            node.operand,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=vector,
        )
        if isinstance(node.op, ast.USub):
            if simd_dtype == "DType.bool":
                return f"(~{operand})" if vector else f"(not {operand})"
            return f"(-{operand})"
        if isinstance(node.op, ast.UAdd):
            return operand
        if isinstance(node.op, ast.Not):
            return f"(~{operand})" if vector else f"(not {operand})"
        if isinstance(node.op, ast.Invert):
            return f"(~{operand})"
        return operand

    if isinstance(node, ast.BinOp):
        left = _lower_expr(
            node.left,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=vector,
        )
        right = _lower_expr(
            node.right,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=vector,
        )
        if isinstance(node.op, ast.Pow):
            if isinstance(node.right, ast.Constant) and node.right.value == 2:
                op = "&" if simd_dtype == "DType.bool" else "*"
                return f"({left} {op} {left})"
            return f"({left} ** {right})"
        if simd_dtype == "DType.bool":
            if isinstance(node.op, ast.Add):
                return f"({left} | {right})"
            if isinstance(node.op, (ast.Mult, ast.BitAnd)):
                return f"({left} & {right})"
            if isinstance(node.op, ast.BitOr):
                return f"({left} | {right})"
            return f"({left} ^ {right})"
        symbol = _BINOP_SYMBOLS.get(type(node.op), "+")
        return f"({left} {symbol} {right})"

    if isinstance(node, ast.Compare):
        parts: list[str] = []
        lhs = node.left
        for op, rhs in zip(node.ops, node.comparators):
            sym = _CMPOP_SYMBOLS.get(type(op))
            if sym is None:
                continue
            l_str = _lower_expr(
                lhs,
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=vector,
            )
            r_str = _lower_expr(
                rhs,
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=vector,
            )
            parts.append(f"({l_str} {sym} {r_str})")
            lhs = rhs
        if not parts:
            return _format_const(0, simd_dtype, elem_type, vector=vector)
        joiner = " & " if vector else " and "
        return f"({joiner.join(parts)})" if len(parts) > 1 else parts[0]

    if isinstance(node, ast.BoolOp):
        vals = [
            _lower_expr(
                v,
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=vector,
            )
            for v in node.values
        ]
        joiner = (
            (" & " if isinstance(node.op, ast.And) else " | ")
            if vector
            else (" and " if isinstance(node.op, ast.And) else " or ")
        )
        return f"({joiner.join(vals)})"

    if isinstance(node, ast.IfExp):
        cond = _lower_expr(
            node.test,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=vector,
        )
        body = _lower_expr(
            node.body,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=vector,
        )
        orelse = _lower_expr(
            node.orelse,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=vector,
        )
        if vector:
            return f"{cond}.select({body}, {orelse})"
        return f"({body} if {cond} else {orelse})"

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        fname = node.func.id
        if fname == "abs" and len(node.args) == 1:
            inner = _lower_expr(
                node.args[0],
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=vector,
            )
            if simd_dtype == "DType.bool":
                return inner
            if vector:
                zero = _format_const(0, simd_dtype, elem_type, vector=True)
                return f"({inner} < {zero}).select(-{inner}, {inner})"
            zero = _zero_literal(simd_dtype, elem_type)
            return f"(-{inner} if {inner} < {zero} else {inner})"
        if fname in ("int", "float", "bool") and len(node.args) == 1:
            return _lower_expr(
                node.args[0],
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=vector,
            )
        if fname == "ord" and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and len(arg.value) == 1:
                return _format_const(ord(arg.value), simd_dtype, elem_type, vector=vector)

    return "chunk" if vector else "x"


def _validate_semantics(
    tree: ast.AST,
    top_functions: list[ast.FunctionDef],
) -> list[str]:
    """Reject Python constructs whose semantics cannot be preserved faithfully."""
    diagnostics: list[str] = []

    for fn_node in top_functions:
        lineno = getattr(fn_node, "lineno", 0) or 0
        defaults = _extract_default_literals(fn_node)
        posonly = [a.arg for a in fn_node.args.posonlyargs]
        reg_args = [a.arg for a in fn_node.args.args]
        all_pos = posonly + reg_args

        if len(posonly) > 1:
            for pname in posonly[1:]:
                diagnostics.append(
                    f"unsupported_posonly_param:{fn_node.name}.{pname}:L{lineno}"
                )

        for pname in all_pos[1:]:
            if pname not in defaults:
                diagnostics.append(
                    f"unsupported_required_param:{fn_node.name}.{pname}:L{lineno}"
                )

        if fn_node.args.vararg is not None:
            diagnostics.append(
                f"unsupported_vararg:{fn_node.name}.{fn_node.args.vararg.arg}:L{lineno}"
            )
        if fn_node.args.kwarg is not None:
            diagnostics.append(
                f"unsupported_kwarg:{fn_node.name}.{fn_node.args.kwarg.arg}:L{lineno}"
            )
        for kw_arg in fn_node.args.kwonlyargs:
            if kw_arg.arg not in defaults:
                diagnostics.append(
                    f"unsupported_required_param:{fn_node.name}.{kw_arg.arg}:L{lineno}"
                )

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0) or 0

        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            if fname in ("sum", "max", "min"):
                if any(isinstance(a, ast.Starred) for a in node.args):
                    diagnostics.append(f"unsupported_{fname}_starred_args:L{lineno}")
                if len(node.args) > 1:
                    if fname == "sum":
                        diagnostics.append(f"unsupported_sum_start:L{lineno}")
                    else:
                        diagnostics.append(f"unsupported_{fname}_args:L{lineno}")
                for kw in node.keywords:
                    if fname == "sum" and kw.arg == "start":
                        diagnostics.append(f"unsupported_sum_start:L{lineno}")
                    else:
                        diagnostics.append(f"unsupported_{fname}_kwargs:L{lineno}")

        elif isinstance(node, (ast.GeneratorExp, ast.ListComp)):
            if len(node.generators) != 1:
                diagnostics.append(f"unsupported_multi_generator:L{lineno}")
            for gen in node.generators:
                if gen.ifs:
                    diagnostics.append(f"unsupported_comp_filter:L{lineno}")
            if len(node.generators) == 1:
                gen = node.generators[0]
                if not (
                    isinstance(gen.target, ast.Name)
                    and isinstance(node.elt, ast.Name)
                    and node.elt.id == gen.target.id
                ):
                    diagnostics.append(f"unsupported_comp_transform:L{lineno}")

    return list(dict.fromkeys(diagnostics))


def _extract_default_literals(fn_node: ast.FunctionDef) -> dict[str, Any]:
    """Map parameter names with literal defaults to their constant values."""
    pos_args = [a.arg for a in (*fn_node.args.posonlyargs, *fn_node.args.args)]
    defaults = fn_node.args.defaults
    result: dict[str, Any] = {}
    if defaults:
        for name, default_node in zip(pos_args[-len(defaults) :], defaults):
            if isinstance(default_node, ast.Constant) and isinstance(
                default_node.value, (int, float, bool)
            ):
                result[name] = default_node.value
    for kw_arg, kw_default in zip(fn_node.args.kwonlyargs, fn_node.args.kw_defaults):
        if (
            kw_default is not None
            and isinstance(kw_default, ast.Constant)
            and isinstance(kw_default.value, (int, float, bool))
        ):
            result[kw_arg.arg] = kw_default.value
    return result


def _detect_pattern(
    fn_node: ast.FunctionDef,
    data_param: str | None,
) -> tuple[str, ast.AST | None, ast.AST | None, str | None]:
    """Classify common numeric/vector/byte-scan Python function patterns.

    Returns ``(kind, value_expr, filter_cond, elem_var)`` where ``kind`` is one of:
    ``"sum_reduction"``, ``"max_reduction"``, ``"min_reduction"``,
    ``"count_filter"``, ``"len_count"``, ``"elementwise_map"``, ``"generic_reduce"``.
    """
    body = [
        stmt
        for stmt in fn_node.body
        if not (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        )
    ]

    # Single-return patterns.
    if len(body) == 1 and isinstance(body[0], ast.Return):
        val = body[0].value
        if isinstance(val, ast.Call) and isinstance(val.func, ast.Name):
            fname = val.func.id
            if fname == "len" and len(val.args) == 1:
                return ("len_count", None, None, None)
            if fname in ("sum", "max", "min") and val.args:
                arg0 = val.args[0]
                if isinstance(arg0, (ast.GeneratorExp, ast.ListComp)) and len(arg0.generators) == 1:
                    gen = arg0.generators[0]
                    elem_var = gen.target.id if isinstance(gen.target, ast.Name) else None
                    cond: ast.AST | None = None
                    if len(gen.ifs) == 1:
                        cond = gen.ifs[0]
                    elif len(gen.ifs) > 1:
                        cond = ast.BoolOp(op=ast.And(), values=list(gen.ifs))
                    if (
                        fname == "sum"
                        and cond is not None
                        and isinstance(arg0.elt, ast.Constant)
                        and arg0.elt.value == 1
                    ):
                        return ("count_filter", arg0.elt, cond, elem_var)
                    return (f"{fname}_reduction", arg0.elt, cond, elem_var)
                return (f"{fname}_reduction", None, None, None)
        if isinstance(val, ast.ListComp) and len(val.generators) == 1:
            gen = val.generators[0]
            elem_var = gen.target.id if isinstance(gen.target, ast.Name) else None
            cond = None
            if len(gen.ifs) == 1:
                cond = gen.ifs[0]
            elif len(gen.ifs) > 1:
                cond = ast.BoolOp(op=ast.And(), values=list(gen.ifs))
            return ("elementwise_map", val.elt, cond, elem_var)
        if val is not None:
            return ("generic_reduce", val, None, data_param)

    # Loop-based accumulation / filtering / elementwise patterns.
    for stmt in body:
        if isinstance(stmt, ast.For):
            elem_var = stmt.target.id if isinstance(stmt.target, ast.Name) else None
            if len(stmt.body) == 1 and isinstance(stmt.body[0], ast.If):
                if_node = stmt.body[0]
                if if_node.body and isinstance(if_node.body[0], ast.AugAssign):
                    return ("count_filter", if_node.body[0].value, if_node.test, elem_var)
                if if_node.body and isinstance(if_node.body[0], ast.Assign):
                    return ("elementwise_map", if_node.body[0].value, if_node.test, elem_var)
            for inner in stmt.body:
                if isinstance(inner, ast.AugAssign) and isinstance(inner.op, ast.Add):
                    return ("sum_reduction", inner.value, None, elem_var)
                if isinstance(inner, ast.Assign) and isinstance(inner.value, ast.Call):
                    if isinstance(inner.value.func, ast.Name) and inner.value.func.id in (
                        "max",
                        "min",
                    ):
                        return (f"{inner.value.func.id}_reduction", None, None, elem_var)

        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.ListComp):
            lc = stmt.value
            if len(lc.generators) == 1:
                gen = lc.generators[0]
                elem_var = gen.target.id if isinstance(gen.target, ast.Name) else None
                cond = gen.ifs[0] if len(gen.ifs) == 1 else None
                return ("elementwise_map", lc.elt, cond, elem_var)

    # Fallback: locate first arithmetic or return expression inside the body.
    for node in ast.walk(fn_node):
        if isinstance(node, ast.BinOp):
            return ("elementwise_map", node, None, data_param)
        if isinstance(node, ast.Compare):
            return ("count_filter", None, node, data_param)

    return ("sum_reduction", None, None, data_param)


def _emit_kernel_function(
    fn_node: ast.FunctionDef,
    *,
    safe_module: str,
    simd_dtype: str,
    elem_type: str,
) -> tuple[str, str]:
    """Emit one SovereignKernelABI v1 exported Mojo kernel function."""
    safe_fn = _sanitize_ident(fn_node.name, fallback="fn")
    symbol = f"fp_mojo_{safe_module}_{safe_fn}"

    pos_args = [a.arg for a in (*fn_node.args.posonlyargs, *fn_node.args.args)]
    data_param = pos_args[0] if pos_args else None
    defaults = _extract_default_literals(fn_node)
    extra_params: dict[str, str] = {}
    for pname in pos_args[1:]:
        extra_params[pname] = f"p_{_sanitize_ident(pname, fallback='arg')}"

    kind, value_expr, filter_cond, elem_var = _detect_pattern(fn_node, data_param)
    zero = _zero_literal(simd_dtype, elem_type)

    lines: list[str] = [
        f'@export("{symbol}", ABI="C")',
        f"fn {symbol}(",
        f"    data: UnsafePointer[{elem_type}],",
        "    length: UInt64,",
        f"    out_ptr: UnsafePointer[{elem_type}],",
        "    out_len: UInt64,",
        "    out_err: UnsafePointer[Int64],",
        "    out_err_len: UInt64,",
        ") -> Int32:",
        f'    """Crystallized SovereignKernelABI v1 kernel for `{safe_fn}` ({kind})."""',
        "    if not out_ptr or out_len < 1:",
        "        _write_err(out_err, out_err_len, Int64(ERR_NULL_OUT_PTR))",
        "        return ERR_NULL_OUT_PTR",
        "    var n = Int(length)",
        "    if n > 0 and not data:",
        "        _write_err(out_err, out_err_len, Int64(ERR_NULL_DATA_PTR))",
        "        return ERR_NULL_DATA_PTR",
    ]

    for orig_name, local_name in extra_params.items():
        dval = defaults.get(orig_name, 0)
        lines.append(
            f"    var {local_name}: {elem_type} = "
            f"{_format_const(dval, simd_dtype, elem_type, vector=False)}"
        )

    if kind == "elementwise_map":
        vec_val = _lower_expr(
            value_expr,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=True,
        )
        scl_val = _lower_expr(
            value_expr,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=False,
        )
        if filter_cond is not None:
            vec_cond = _lower_expr(
                filter_cond,
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=True,
            )
            scl_cond = _lower_expr(
                filter_cond,
                elem_var=elem_var,
                data_param=data_param,
                extra_params=extra_params,
                simd_dtype=simd_dtype,
                elem_type=elem_type,
                vector=False,
            )
            vec_zero = _format_const(0, simd_dtype, elem_type, vector=True)
            vec_expr = f"{vec_cond}.select({vec_val}, {vec_zero})"
            scl_expr = f"({scl_val} if {scl_cond} else {zero})"
        else:
            vec_expr = vec_val
            scl_expr = scl_val

        lines.extend(
            [
                "    var out_cap = Int(out_len)",
                "    var limit = n if n < out_cap else out_cap",
                "    var i: Int = 0",
                "    while i + SIMD_WIDTH <= limit:",
                "        var chunk = data.load[width=SIMD_WIDTH](i)",
                f"        var mapped = {vec_expr}",
                "        out_ptr.store[width=SIMD_WIDTH](i, mapped)",
                "        i += SIMD_WIDTH",
                "    while i < limit:",
                "        var x = data[i]",
                f"        out_ptr[i] = {scl_expr}",
                "        i += 1",
                "    _write_err(out_err, out_err_len, 0)",
                "    return ERR_OK",
            ]
        )
        return symbol, "\n".join(lines)

    if kind in ("max_reduction", "min_reduction"):
        is_max = kind == "max_reduction"
        if simd_dtype == "DType.bool":
            reduce_op = "reduce_or" if is_max else "reduce_and"
            cmp_sym = "|" if is_max else "&"
            lines.extend(
                [
                    "    if n == 0:",
                    f"        out_ptr[0] = {zero}",
                    "        _write_err(out_err, out_err_len, 0)",
                    "        return ERR_OK",
                    "    var acc: Bool = data[0]",
                    "    var i: Int = 0",
                    "    while i + SIMD_WIDTH <= n:",
                    "        var chunk = data.load[width=SIMD_WIDTH](i)",
                    f"        acc = acc {cmp_sym} chunk.{reduce_op}()",
                    "        i += SIMD_WIDTH",
                    "    while i < n:",
                    f"        acc = acc {cmp_sym} data[i]",
                    "        i += 1",
                    "    out_ptr[0] = acc",
                    "    _write_err(out_err, out_err_len, 0)",
                    "    return ERR_OK",
                ]
            )
            return symbol, "\n".join(lines)

        cmp_op = ">" if is_max else "<"
        reduce_fn = "reduce_max" if is_max else "reduce_min"
        lines.extend(
            [
                "    if n == 0:",
                f"        out_ptr[0] = {zero}",
                "        _write_err(out_err, out_err_len, 0)",
                "        return ERR_OK",
                f"    var best: {elem_type} = data[0]",
                "    var i: Int = 0",
                "    while i + SIMD_WIDTH <= n:",
                "        var chunk = data.load[width=SIMD_WIDTH](i)",
                f"        var lane_best = chunk.{reduce_fn}()",
                f"        if lane_best {cmp_op} best:",
                "            best = lane_best",
                "        i += SIMD_WIDTH",
                "    while i < n:",
                "        var x = data[i]",
                f"        if x {cmp_op} best:",
                "            best = x",
                "        i += 1",
                "    out_ptr[0] = best",
                "    _write_err(out_err, out_err_len, 0)",
                "    return ERR_OK",
            ]
        )
        return symbol, "\n".join(lines)

    if kind == "count_filter":
        vec_cond = _lower_expr(
            filter_cond,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=True,
        )
        scl_cond = _lower_expr(
            filter_cond,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=False,
        )
        if simd_dtype == "DType.bool":
            lines.extend(
                [
                    "    var hits: Bool = False",
                    "    var i: Int = 0",
                    "    while i + SIMD_WIDTH <= n:",
                    "        var chunk = data.load[width=SIMD_WIDTH](i)",
                    f"        var mask = {vec_cond}",
                    "        hits = hits | mask.reduce_or()",
                    "        i += SIMD_WIDTH",
                    "    while i < n:",
                    "        var x = data[i]",
                    f"        if {scl_cond}:",
                    "            hits = True",
                    "        i += 1",
                    "    out_ptr[0] = hits",
                    "    _write_err(out_err, out_err_len, 0)",
                    "    return ERR_OK",
                ]
            )
            return symbol, "\n".join(lines)

        lines.extend(
            [
                "    var hits: UInt64 = 0",
                "    var i: Int = 0",
                "    while i + SIMD_WIDTH <= n:",
                "        var chunk = data.load[width=SIMD_WIDTH](i)",
                f"        var mask = {vec_cond}",
                "        hits += UInt64(mask.cast[DType.uint8]().reduce_add())",
                "        i += SIMD_WIDTH",
                "    while i < n:",
                "        var x = data[i]",
                f"        if {scl_cond}:",
                "            hits += 1",
                "        i += 1",
                f"    out_ptr[0] = {elem_type}(hits)",
                "    _write_err(out_err, out_err_len, 0)",
                "    return ERR_OK",
            ]
        )
        return symbol, "\n".join(lines)

    if kind == "len_count":
        lines.extend(
            [
                "    var count: UInt64 = 0",
                "    var i: Int = 0",
                "    while i + SIMD_WIDTH <= n:",
                "        var _chunk = data.load[width=SIMD_WIDTH](i)",
                "        var _ones = SIMD[DType.uint8, SIMD_WIDTH](1)",
                "        count += UInt64(_ones.reduce_add())",
                "        i += SIMD_WIDTH",
                "    while i < n:",
                "        count += 1",
                "        i += 1",
                f"    out_ptr[0] = {elem_type}(1 if count > 0 else 0)"
                if simd_dtype == "DType.bool"
                else f"    out_ptr[0] = {elem_type}(count)",
                "    _write_err(out_err, out_err_len, 0)",
                "    return ERR_OK",
            ]
        )
        return symbol, "\n".join(lines)

    # sum_reduction and generic_reduce
    vec_val = (
        _lower_expr(
            value_expr,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=True,
        )
        if value_expr is not None
        else "chunk"
    )
    scl_val = (
        _lower_expr(
            value_expr,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=False,
        )
        if value_expr is not None
        else "x"
    )
    if filter_cond is not None:
        vec_cond = _lower_expr(
            filter_cond,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=True,
        )
        scl_cond = _lower_expr(
            filter_cond,
            elem_var=elem_var,
            data_param=data_param,
            extra_params=extra_params,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
            vector=False,
        )
        vec_zero = _format_const(0, simd_dtype, elem_type, vector=True)
        vec_term = f"{vec_cond}.select({vec_val}, {vec_zero})"
        scl_term = f"({scl_val} if {scl_cond} else {zero})"
    else:
        vec_term = vec_val
        scl_term = scl_val

    if simd_dtype == "DType.bool":
        lines.extend(
            [
                "    var acc = SIMD[DType.bool, SIMD_WIDTH](False)",
                "    var i: Int = 0",
                "    while i + SIMD_WIDTH <= n:",
                "        var chunk = data.load[width=SIMD_WIDTH](i)",
                f"        acc = acc | {vec_term}",
                "        i += SIMD_WIDTH",
                "    var total: Bool = acc.reduce_or()",
                "    while i < n:",
                "        var x = data[i]",
                f"        total = total | {scl_term}",
                "        i += 1",
                "    out_ptr[0] = total",
                "    _write_err(out_err, out_err_len, 0)",
                "    return ERR_OK",
            ]
        )
        return symbol, "\n".join(lines)

    lines.extend(
        [
            f"    var acc = SIMD[{simd_dtype}, SIMD_WIDTH](0)",
            "    var i: Int = 0",
            "    while i + SIMD_WIDTH <= n:",
            "        var chunk = data.load[width=SIMD_WIDTH](i)",
            f"        acc += {vec_term}",
            "        i += SIMD_WIDTH",
            f"    var total: {elem_type} = acc.reduce_add()",
            "    while i < n:",
            "        var x = data[i]",
            f"        total += {scl_term}",
            "        i += 1",
            "    out_ptr[0] = total",
            "    _write_err(out_err, out_err_len, 0)",
            "    return ERR_OK",
        ]
    )
    return symbol, "\n".join(lines)


def _synthesize_mojo_source(
    functions: list[ast.FunctionDef],
    *,
    safe_module: str,
    simd_dtype: str,
    elem_type: str,
) -> tuple[str, tuple[str, ...]]:
    """Synthesize a complete SovereignKernelABI v1 Mojo source module."""
    header = "\n".join(
        [
            f"# SovereignKernelABI v{SOVEREIGN_KERNEL_ABI_VERSION} — Crystallized Mojo SIMD Kernel",
            f"# Module: {safe_module}",
            f"# SIMD DType: {simd_dtype} ({elem_type})",
            "# Matches fractalpus-mojo/sovereign_kernel.mojo slice-pair C-ABI conventions.",
            "",
            "from memory import UnsafePointer",
            "from sys.info import simdwidthof",
            "",
            f"alias SOVEREIGN_KERNEL_ABI_VERSION: UInt32 = {SOVEREIGN_KERNEL_ABI_VERSION}",
            f"alias SIMD_WIDTH: Int = simdwidthof[{simd_dtype}]()",
            "",
            "alias ERR_OK: Int32 = 0",
            "alias ERR_NULL_OUT_PTR: Int32 = -1",
            "alias ERR_NULL_DATA_PTR: Int32 = -2",
            "",
            "",
            "@always_inline",
            "fn _write_err(out_err: UnsafePointer[Int64], out_err_len: UInt64, code: Int64):",
            "    if out_err and out_err_len >= 1:",
            "        out_err[0] = code",
            "",
            "",
            '@export("fp_mojo_abi_version", ABI="C")',
            "fn fp_mojo_abi_version() -> UInt32:",
            '    """Return SovereignKernelABI version for Blood sys_ffi compatibility handshake."""',
            "    return SOVEREIGN_KERNEL_ABI_VERSION",
        ]
    )

    symbols: list[str] = ["fp_mojo_abi_version"]
    blocks: list[str] = [header]
    seen_symbols: set[str] = set(symbols)

    for fn_node in functions:
        symbol, fn_src = _emit_kernel_function(
            fn_node,
            safe_module=safe_module,
            simd_dtype=simd_dtype,
            elem_type=elem_type,
        )
        # Ensure unique exported symbol names if sanitized names collide.
        if symbol in seen_symbols:
            suffix = 2
            while f"{symbol}_{suffix}" in seen_symbols:
                suffix += 1
            new_symbol = f"{symbol}_{suffix}"
            fn_src = fn_src.replace(symbol, new_symbol, 2)
            symbol = new_symbol
        seen_symbols.add(symbol)
        symbols.append(symbol)
        blocks.append(fn_src)

    return "\n\n\n".join(blocks) + "\n", tuple(symbols)


def _build_decision_effect(
    *,
    module_name: str,
    abi_valid: bool,
    exported_count: int,
    diagnostics: tuple[str, ...],
) -> dict[str, Any]:
    claimed_state = "EFFECTIVE" if abi_valid else "INVOKED"
    return {
        "schema_version": "DecisionEffectV1",
        "producer_id": "fractalpus.crystallizer.mojo_transpiler",
        "consumer_id": "fractalpus.crystallizer.pipeline",
        "claimed_state": claimed_state,
        "crashed": False,
        "behavioral_delta": {
            "before": "python_ast_source",
            "after": (
                f"sovereign_kernel_abi_v{SOVEREIGN_KERNEL_ABI_VERSION}:"
                f"{module_name}:exports={exported_count}:valid={abi_valid}"
            ),
            "abi_valid": abi_valid,
            "exported_count": exported_count,
            "diagnostic_count": len(diagnostics),
        },
    }


def _emit_provenance_decision(
    *,
    ops_dir: Path | str,
    module_name: str,
    abi_valid: bool,
    source_sha256: str,
    exported_symbols: tuple[str, ...],
    diagnostics: tuple[str, ...],
) -> None:
    try:
        from fractalpus.merkle_provenance.ledger import record_provenance_decision

        record_provenance_decision(
            __name__,
            surface="crystallizer.mojo_transpiler",
            event="transpile_python_to_mojo",
            consumer="fractalpus.crystallizer.pipeline",
            before="python_ast_source",
            after=(
                f"mojo_abi_v{SOVEREIGN_KERNEL_ABI_VERSION}:{module_name}"
                if abi_valid
                else None
            ),
            ops_dir=Path(ops_dir),
            module_name=module_name,
            abi_valid=abi_valid,
            source_sha256=source_sha256,
            exported_symbols=list(exported_symbols),
            diagnostic_count=len(diagnostics),
        )
    except Exception:
        # Best-effort telemetry: never fail pure transpilation if ledger is unavailable.
        pass


def transpile_python_to_mojo(
    python_source: str,
    *,
    module_name: str = "crystallized",
    simd_dtype: str = "DType.float64",
    ops_dir: Path | str | None = None,
) -> MojoTranspileResult:
    """Transpile pure deterministic Python numeric/vector functions to Mojo SIMD kernels."""
    safe_module = _sanitize_ident(module_name, fallback="crystallized")
    diagnostics: list[str] = []
    exported_symbols: tuple[str, ...] = ()
    mojo_source = ""

    elem_type = _SUPPORTED_SIMD_DTYPES.get(simd_dtype)
    if elem_type is None:
        supported = ", ".join(sorted(_SUPPORTED_SIMD_DTYPES))
        diagnostics.append(f"unsupported_simd_dtype:{simd_dtype}:expected=[{supported}]")
    else:
        try:
            tree = ast.parse(python_source)
        except SyntaxError as exc:
            diagnostics.append(f"syntax_error:{exc.msg}:L{exc.lineno or 0}")
            tree = None

        if tree is not None:
            ast_issues = _validate_ast_safety(tree)
            diagnostics.extend(ast_issues)

            top_functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
            if not top_functions:
                diagnostics.append("no_functions_found")
            else:
                diagnostics.extend(_validate_semantics(tree, top_functions))

            if not diagnostics:
                mojo_source, exported_symbols = _synthesize_mojo_source(
                    top_functions,
                    safe_module=safe_module,
                    simd_dtype=simd_dtype,
                    elem_type=elem_type,
                )

    abi_ok, abi_issues = validate_mojo_kernel_abi(mojo_source)
    all_diagnostics = tuple(dict.fromkeys([*diagnostics, *abi_issues]))
    abi_valid = (len(diagnostics) == 0) and abi_ok
    source_sha256 = hashlib.sha256(mojo_source.encode("utf-8")).hexdigest()

    decision_effect = _build_decision_effect(
        module_name=safe_module,
        abi_valid=abi_valid,
        exported_count=len(exported_symbols),
        diagnostics=all_diagnostics,
    )

    if ops_dir is not None:
        _emit_provenance_decision(
            ops_dir=ops_dir,
            module_name=safe_module,
            abi_valid=abi_valid,
            source_sha256=source_sha256,
            exported_symbols=exported_symbols,
            diagnostics=all_diagnostics,
        )

    return MojoTranspileResult(
        module_name=safe_module,
        exported_symbols=exported_symbols,
        mojo_source=mojo_source,
        source_sha256=source_sha256,
        abi_version=SOVEREIGN_KERNEL_ABI_VERSION,
        abi_valid=abi_valid,
        diagnostics=all_diagnostics,
        decision_effect=decision_effect,
    )
