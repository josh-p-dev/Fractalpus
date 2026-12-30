# wiring-exempt: reason=OURO04 disjoint lane owns fractalpus/crystallizer; external CLI/MCP wiring queued in post-merge integration wave expiry=2027-03-31
"""Pure Python 3.10+ AST-validated transpiler from deterministic S0 Python to Blood v0.0.23.

Enforces the pure S0 subset (no eval/exec/dynamic imports/network/subprocess/OS side effects
and zero ``std.Unsafe`` per Fractalpus Blood Guard #6), emits comment-safe ``//``-only
Blood source with ``namespace`` (no trailing semicolons, no ``let mut``), and optionally
verifies generated ``.blood`` source against ``blood check`` using an isolated ``--db``
directory (Blood Guard #1). Never invokes ``blood doctor`` (Blood Guard #7).
"""

from __future__ import annotations

import ast
import hashlib
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "BloodTranspileResult",
    "transpile_python_to_blood",
    "verify_blood_source_via_cli",
]

_DECISION_EFFECT_SCHEMA = "DecisionEffectV1"
_ORGAN_ID = "fractalpus.crystallizer.blood_transpiler"
_CONSUMER_ID = "fractalpus.crystallizer.pipeline"

_FORBIDDEN_CALLS: frozenset[str] = frozenset(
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
        "getattr",
        "setattr",
        "delattr",
    }
)

_FORBIDDEN_MODULES: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "urllib",
        "http",
        "requests",
        "httpx",
        "os",
        "shutil",
        "ctypes",
        "multiprocessing",
        "threading",
        "asyncio",
        "pathlib",
        "sqlite3",
        "ftplib",
        "smtplib",
        "ssl",
        "webbrowser",
        "importlib",
        "sys",
        "io",
        "pickle",
        "marshal",
        "tempfile",
        "builtins",
        "signal",
        "resource",
        "pty",
        "mmap",
        "secrets",
    }
)

_FORBIDDEN_ATTR_CALLS: frozenset[str] = frozenset(
    {
        "system",
        "popen",
        "popen2",
        "popen3",
        "popen4",
        "execv",
        "execve",
        "execl",
        "execlp",
        "spawnl",
        "spawnv",
        "fork",
        "urlopen",
        "urlretrieve",
    }
)

_TYPE_MAP: dict[str, str] = {
    "int": "i64",
    "float": "f64",
    "bool": "bool",
    "str": "str",
    "None": "()",
}

_BLOOD_RESERVED_KEYWORDS: frozenset[str] = frozenset(
    {
        "region",
        "recur",
        "fn",
        "let",
        "pub",
        "priv",
        "struct",
        "enum",
        "trait",
        "impl",
        "namespace",
        "needs",
        "fails",
        "provide",
        "match",
        "loop",
        "move",
        "mut",
        "view",
        "linear",
        "type",
        "where",
        "requires",
        "ensures",
        "defer",
        "errdefer",
        "fail",
        "catch",
        "try",
        "test",
        "const",
        "true",
        "false",
    }
)

_NAMESPACE_SEG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BLOCK_COMMENT_RE = re.compile(r"/\*|\*/")
_UNSAFE_RE = re.compile(r"\bstd\.Unsafe\b")

_BIN_OP_MAP: dict[type[ast.operator], str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "/",
    ast.Mod: "%",
    ast.BitOr: "|",
    ast.BitAnd: "&",
    ast.BitXor: "^",
    ast.LShift: "<<",
    ast.RShift: ">>",
}

_CMP_OP_MAP: dict[type[ast.cmpop], str] = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
}

_AUG_OP_MAP: dict[type[ast.operator], str] = {
    ast.Add: "+=",
    ast.Sub: "-=",
    ast.Mult: "*=",
    ast.Div: "/=",
    ast.FloorDiv: "/=",
    ast.Mod: "%=",
    ast.BitOr: "|=",
    ast.BitAnd: "&=",
    ast.BitXor: "^=",
    ast.LShift: "<<=",
    ast.RShift: ">>=",
}


@dataclass(frozen=True)
class BloodTranspileResult:
    """Result of AST-validating and transpiling Python S0 source to Blood v0.0.23."""

    module_name: str
    function_names: tuple[str, ...]
    blood_source: str
    source_sha256: str
    ast_valid: bool
    diagnostics: tuple[str, ...]
    verified_by_blood_cli: bool
    cli_status: str
    cli_output: str
    decision_effect: dict[str, Any]
    function_signatures: tuple[dict[str, Any], ...] = ()
    crate_manifest: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "module_name": self.module_name,
            "function_names": list(self.function_names),
            "blood_source": self.blood_source,
            "source_sha256": self.source_sha256,
            "ast_valid": self.ast_valid,
            "diagnostics": list(self.diagnostics),
            "verified_by_blood_cli": self.verified_by_blood_cli,
            "cli_status": self.cli_status,
            "cli_output": self.cli_output,
            "decision_effect": dict(self.decision_effect),
            "function_signatures": [dict(sig) for sig in self.function_signatures],
            "crate_manifest": self.crate_manifest,
        }


def _resolve_blood_bin(blood_bin: str | Path | None) -> str | None:
    if blood_bin is not None:
        candidate = Path(blood_bin)
        if candidate.is_file():
            return str(candidate)
        return shutil.which(str(blood_bin))
    return shutil.which("blood")


def _build_decision_effect(
    claimed_state: str,
    *,
    outcome_status: str | None = None,
    crashed: bool = False,
) -> dict[str, Any]:
    canonical = (
        claimed_state
        if claimed_state in {"AVAILABLE", "ENABLED", "INVOKED", "CONSUMED", "EFFECTIVE"}
        else ("EFFECTIVE" if claimed_state in {"verified", "transpiled"} else "INVOKED")
    )
    return {
        "schema_version": _DECISION_EFFECT_SCHEMA,
        "producer_id": _ORGAN_ID,
        "consumer_id": _CONSUMER_ID,
        "claimed_state": canonical,
        "crashed": crashed,
        "behavioral_delta": {
            "before": "python_s0_candidate",
            "after": outcome_status if outcome_status is not None else claimed_state,
        },
    }


def _sanitize_ident(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if cleaned in _BLOOD_RESERVED_KEYWORDS:
        return f"r#{cleaned}"
    return cleaned


def _sanitize_comment_line(text: str) -> str:
    return _BLOCK_COMMENT_RE.sub("", text.replace("\r", " ").replace("\n", " ")).strip()


def _escape_blood_str(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        .replace("$", "\\$")
    )


def _validate_namespace(namespace: str) -> tuple[bool, str]:
    raw = str(namespace or "").strip().rstrip(";").strip()
    if not raw:
        return False, "invalid_namespace:empty"
    parts = raw.split(".")
    for seg in parts:
        if not _NAMESPACE_SEG_RE.match(seg):
            return False, f"invalid_namespace:{raw}"
    return True, raw


def _dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _map_annotation(ann: ast.AST | None) -> str | None:
    if ann is None:
        return None
    if isinstance(ann, ast.Constant) and ann.value is None:
        return "()"
    if isinstance(ann, ast.Name):
        return _TYPE_MAP.get(ann.id)
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        return _TYPE_MAP.get(ann.value.strip())
    return None


def _validate_s0_tree(python_source: str, tree: ast.Module) -> list[str]:
    diagnostics: list[str] = []

    for lineno, line in enumerate(python_source.splitlines(), start=1):
        if _UNSAFE_RE.search(line):
            diagnostics.append(f"forbidden_token:std.Unsafe:L{lineno}")

    forbidden_aliases: set[str] = set()
    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0) or 0
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_MODULES:
                    diagnostics.append(f"forbidden_import:{alias.name}:L{lineno}")
                    forbidden_aliases.add(alias.asname or root)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".", 1)[0] if mod else ""
            if root in _FORBIDDEN_MODULES:
                diagnostics.append(f"forbidden_import:{mod}:L{lineno}")
                for alias in node.names:
                    forbidden_aliases.add(alias.asname or alias.name)
            elif root == "":
                for alias in node.names:
                    if alias.name in _FORBIDDEN_MODULES:
                        diagnostics.append(f"forbidden_import:{alias.name}:L{lineno}")
                        forbidden_aliases.add(alias.asname or alias.name)

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0) or 0
        if isinstance(node, ast.AsyncFunctionDef):
            diagnostics.append(f"forbidden_construct:async_def:L{lineno}")
        elif isinstance(node, ast.AsyncFor):
            diagnostics.append(f"forbidden_construct:async_for:L{lineno}")
        elif isinstance(node, ast.Await):
            diagnostics.append(f"forbidden_construct:await:L{lineno}")
        elif isinstance(node, (ast.Yield, ast.YieldFrom)):
            diagnostics.append(f"forbidden_construct:yield:L{lineno}")
        elif isinstance(node, ast.Global):
            diagnostics.append(f"forbidden_construct:global:L{lineno}")
        elif isinstance(node, ast.Nonlocal):
            diagnostics.append(f"forbidden_construct:nonlocal:L{lineno}")
        elif isinstance(node, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)
        ):
            diagnostics.append(f"forbidden_construct:try:L{lineno}")
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            diagnostics.append(f"forbidden_construct:with:L{lineno}")
        elif isinstance(node, ast.Lambda):
            diagnostics.append(f"forbidden_construct:lambda:L{lineno}")
        elif isinstance(node, ast.Delete):
            diagnostics.append(f"forbidden_construct:delete:L{lineno}")
        elif isinstance(node, ast.Raise):
            diagnostics.append(f"forbidden_construct:raise:L{lineno}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname in _FORBIDDEN_CALLS or fname in forbidden_aliases:
                    diagnostics.append(f"forbidden_call:{fname}:L{lineno}")
            elif isinstance(node.func, ast.Attribute):
                dotted = _dotted_name(node.func)
                root = dotted.split(".", 1)[0] if dotted else ""
                if (
                    root in _FORBIDDEN_MODULES
                    or root in forbidden_aliases
                    or node.func.attr in _FORBIDDEN_ATTR_CALLS
                ):
                    label = dotted or node.func.attr
                    diagnostics.append(f"forbidden_call:{label}:L{lineno}")

    # Deduplicate while preserving deterministic ordering.
    return sorted(set(diagnostics))


class _BloodEmitter:
    """Emit Blood v0.0.23 S0 code from a validated Python AST."""

    def __init__(self, namespace: str) -> None:
        self.namespace = namespace
        self.diagnostics: list[str] = []
        self._fn_return_types: dict[str, str] = {}
        self._const_types: dict[str, str] = {}
        self.function_signatures: list[dict[str, Any]] = []

    def _infer_expr_type(self, expr: ast.AST, env: dict[str, str]) -> str:
        if isinstance(expr, ast.Constant):
            if isinstance(expr.value, bool):
                return "bool"
            if isinstance(expr.value, int):
                return "i64"
            if isinstance(expr.value, float):
                return "f64"
            if isinstance(expr.value, str):
                return "str"
            if expr.value is None:
                return "()"
        if isinstance(expr, ast.Name):
            return env.get(expr.id) or self._const_types.get(expr.id) or "i64"
        if isinstance(expr, (ast.BoolOp, ast.Compare)):
            return "bool"
        if isinstance(expr, ast.UnaryOp):
            if isinstance(expr.op, ast.Not):
                return "bool"
            return self._infer_expr_type(expr.operand, env)
        if isinstance(expr, ast.BinOp):
            lt = self._infer_expr_type(expr.left, env)
            rt = self._infer_expr_type(expr.right, env)
            if lt == "str" or rt == "str":
                return "str"
            if lt == "f64" or rt == "f64":
                return "f64"
            return "i64"
        if isinstance(expr, ast.IfExp):
            return self._infer_expr_type(expr.body, env)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            cname = expr.func.id
            if cname in {"int", "len"}:
                return "i64"
            if cname == "float":
                return "f64"
            if cname == "bool":
                return "bool"
            if cname == "str":
                return "str"
            if cname in {"abs", "min", "max"} and expr.args:
                return self._infer_expr_type(expr.args[0], env)
            if cname in self._fn_return_types:
                return self._fn_return_types[cname]
        return "i64"

    def _infer_return_type(self, fn: ast.FunctionDef, env: dict[str, str]) -> str:
        explicit = _map_annotation(fn.returns)
        if explicit is not None:
            return explicit
        if fn.returns is not None:
            self.diagnostics.append(
                f"unsupported_annotation:return:{fn.name}:L{fn.lineno}"
            )
        local_env = dict(env)
        inferred: list[str] = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                t = self._infer_expr_type(node.value, local_env)
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in local_env:
                        local_env[target.id] = t
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                t = _map_annotation(node.annotation) or (
                    self._infer_expr_type(node.value, local_env) if node.value else "i64"
                )
                local_env[node.target.id] = t
        for node in ast.walk(fn):
            if isinstance(node, ast.Return):
                if node.value is None:
                    inferred.append("()")
                else:
                    inferred.append(self._infer_expr_type(node.value, local_env))
        if not inferred:
            return "()"
        if "f64" in inferred:
            return "f64"
        if "str" in inferred:
            return "str"
        if all(t == "bool" for t in inferred):
            return "bool"
        if all(t == "()" for t in inferred):
            return "()"
        return "i64"

    def _emit_expr(self, expr: ast.AST, env: dict[str, str]) -> str:
        if isinstance(expr, ast.Constant):
            val = expr.value
            if isinstance(val, bool):
                return "true" if val else "false"
            if isinstance(val, int):
                return str(val)
            if isinstance(val, float):
                s = repr(val)
                if "." not in s and "e" not in s and "E" not in s:
                    s += ".0"
                return s
            if isinstance(val, str):
                return f'"{_escape_blood_str(val)}"'
            if val is None:
                return "()"
            self.diagnostics.append(f"unsupported_constant:{type(val).__name__}:L{expr.lineno}")
            return "0"

        if isinstance(expr, ast.Name):
            return _sanitize_ident(expr.id)

        if isinstance(expr, ast.UnaryOp):
            operand = self._emit_expr(expr.operand, env)
            if isinstance(expr.op, ast.USub):
                return f"(-{operand})"
            if isinstance(expr.op, ast.UAdd):
                return f"({operand})"
            if isinstance(expr.op, ast.Not):
                return f"(!{operand})"
            self.diagnostics.append(f"unsupported_unary_op:{type(expr.op).__name__}:L{expr.lineno}")
            return operand

        if isinstance(expr, ast.BinOp):
            left = self._emit_expr(expr.left, env)
            right = self._emit_expr(expr.right, env)
            lt = self._infer_expr_type(expr.left, env)
            rt = self._infer_expr_type(expr.right, env)
            if isinstance(expr.op, ast.Add) and (lt == "str" or rt == "str"):
                lpart = (
                    _escape_blood_str(expr.left.value)
                    if isinstance(expr.left, ast.Constant) and isinstance(expr.left.value, str)
                    else f"${{{left}}}"
                )
                rpart = (
                    _escape_blood_str(expr.right.value)
                    if isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, str)
                    else f"${{{right}}}"
                )
                return f'"{lpart}{rpart}"'
            op = _BIN_OP_MAP.get(type(expr.op))
            if op is None:
                self.diagnostics.append(f"unsupported_bin_op:{type(expr.op).__name__}:L{expr.lineno}")
                return left
            return f"({left} {op} {right})"

        if isinstance(expr, ast.BoolOp):
            joiner = " && " if isinstance(expr.op, ast.And) else " || "
            parts = [self._emit_expr(v, env) for v in expr.values]
            return f"({joiner.join(parts)})"

        if isinstance(expr, ast.Compare):
            clauses: list[str] = []
            prev = self._emit_expr(expr.left, env)
            for op_node, comp in zip(expr.ops, expr.comparators, strict=True):
                op = _CMP_OP_MAP.get(type(op_node))
                right = self._emit_expr(comp, env)
                if op is None:
                    self.diagnostics.append(
                        f"unsupported_cmp_op:{type(op_node).__name__}:L{expr.lineno}"
                    )
                    clauses.append(f"({prev} == {right})")
                else:
                    clauses.append(f"({prev} {op} {right})")
                prev = right
            if len(clauses) == 1:
                return clauses[0]
            return f"({' && '.join(clauses)})"

        if isinstance(expr, ast.IfExp):
            cond = self._emit_expr(expr.test, env)
            body = self._emit_expr(expr.body, env)
            orelse = self._emit_expr(expr.orelse, env)
            return f"(if {cond} {{ {body} }} else {{ {orelse} }})"

        if isinstance(expr, ast.Call):
            label = (
                expr.func.id
                if isinstance(expr.func, ast.Name)
                else (_dotted_name(expr.func) or "call")
            )
            if expr.keywords:
                self.diagnostics.append(f"unsupported_call_kwargs:{label}:L{expr.lineno}")
                return "()"
            if any(isinstance(a, ast.Starred) for a in expr.args):
                self.diagnostics.append(f"unsupported_call_starred:{label}:L{expr.lineno}")
                return "()"
            if isinstance(expr.func, ast.Name):
                cname = expr.func.id
                args = [self._emit_expr(a, env) for a in expr.args]
                if cname == "round" and len(args) != 1:
                    self.diagnostics.append(f"unsupported_call_arity:round:L{expr.lineno}")
                    return "()"
                if cname == "abs" and len(args) == 1:
                    a = args[0]
                    return f"(if {a} < 0 {{ -{a} }} else {{ {a} }})"
                if cname == "min" and len(args) == 2:
                    a, b = args
                    return f"(if {a} <= {b} {{ {a} }} else {{ {b} }})"
                if cname == "max" and len(args) == 2:
                    a, b = args
                    return f"(if {a} >= {b} {{ {a} }} else {{ {b} }})"
                if cname == "len" and len(args) == 1:
                    return f"({args[0]}.len().to_i64())"
                if cname == "int" and len(args) == 1:
                    at = self._infer_expr_type(expr.args[0], env)
                    return args[0] if at == "i64" else f"({args[0]}.to_i64())"
                if cname == "float" and len(args) == 1:
                    at = self._infer_expr_type(expr.args[0], env)
                    return args[0] if at == "f64" else f"({args[0]}.to_f64())"
                if cname == "bool" and len(args) == 1:
                    at = self._infer_expr_type(expr.args[0], env)
                    if at == "bool":
                        return args[0]
                    if at == "str":
                        return f"({args[0]}.len() > 0)"
                    return f"({args[0]} != 0)"
                return f"{_sanitize_ident(cname)}({', '.join(args)})"
            self.diagnostics.append(f"unsupported_call_expr:L{expr.lineno}")
            return "()"

        self.diagnostics.append(f"unsupported_expr:{type(expr).__name__}:L{expr.lineno}")
        return "()"

    def _emit_stmt(
        self,
        stmt: ast.stmt,
        env: dict[str, str],
        indent: int,
        ret_type: str,
    ) -> list[str]:
        pad = "    " * indent
        lines: list[str] = []

        if isinstance(stmt, ast.Pass):
            lines.append(f"{pad}// pass")
            return lines

        if isinstance(stmt, ast.Expr):
            # Ignore standalone string docstrings inside bodies.
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                return lines
            lines.append(f"{pad}{self._emit_expr(stmt.value, env)}")
            return lines

        if isinstance(stmt, ast.Return):
            if stmt.value is None or ret_type == "()":
                lines.append(f"{pad}return")
            else:
                lines.append(f"{pad}return {self._emit_expr(stmt.value, env)}")
            return lines

        if isinstance(stmt, ast.Break):
            lines.append(f"{pad}break")
            return lines

        if isinstance(stmt, ast.Continue):
            lines.append(f"{pad}continue")
            return lines

        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                self.diagnostics.append(f"unsupported_assign_target:L{stmt.lineno}")
                return lines
            name = stmt.targets[0].id
            bname = _sanitize_ident(name)
            val_expr = self._emit_expr(stmt.value, env)
            if name in env:
                lines.append(f"{pad}{bname} = {val_expr}")
            else:
                vtype = self._infer_expr_type(stmt.value, env)
                env[name] = vtype
                lines.append(f"{pad}let {bname}: {vtype} = {val_expr}")
            return lines

        if isinstance(stmt, ast.AnnAssign):
            if not isinstance(stmt.target, ast.Name):
                self.diagnostics.append(f"unsupported_assign_target:L{stmt.lineno}")
                return lines
            name = stmt.target.id
            bname = _sanitize_ident(name)
            vtype = _map_annotation(stmt.annotation)
            if vtype is None:
                self.diagnostics.append(f"unsupported_annotation:{name}:L{stmt.lineno}")
                vtype = (
                    self._infer_expr_type(stmt.value, env)
                    if stmt.value is not None
                    else "i64"
                )
            if stmt.value is None:
                env[name] = vtype
                default = {"i64": "0", "f64": "0.0", "bool": "false", "str": '""'}.get(
                    vtype, "()"
                )
                lines.append(f"{pad}let {bname}: {vtype} = {default}")
            else:
                val_expr = self._emit_expr(stmt.value, env)
                if name in env:
                    lines.append(f"{pad}{bname} = {val_expr}")
                else:
                    env[name] = vtype
                    lines.append(f"{pad}let {bname}: {vtype} = {val_expr}")
            return lines

        if isinstance(stmt, ast.AugAssign):
            if not isinstance(stmt.target, ast.Name):
                self.diagnostics.append(f"unsupported_aug_assign_target:L{stmt.lineno}")
                return lines
            op = _AUG_OP_MAP.get(type(stmt.op))
            if op is None:
                self.diagnostics.append(
                    f"unsupported_aug_op:{type(stmt.op).__name__}:L{stmt.lineno}"
                )
                return lines
            bname = _sanitize_ident(stmt.target.id)
            val_expr = self._emit_expr(stmt.value, env)
            lines.append(f"{pad}{bname} {op} {val_expr}")
            return lines

        if isinstance(stmt, ast.If):
            return self._emit_if(stmt, env, indent, ret_type, is_elif=False)

        if isinstance(stmt, ast.While):
            if stmt.orelse:
                self.diagnostics.append(f"unsupported_while_else:L{stmt.lineno}")
                return lines
            cond = self._emit_expr(stmt.test, env)
            lines.append(f"{pad}while {cond} {{")
            for inner in stmt.body:
                lines.extend(self._emit_stmt(inner, env, indent + 1, ret_type))
            lines.append(f"{pad}}}")
            return lines

        if isinstance(stmt, ast.For):
            return self._emit_for_range(stmt, env, indent, ret_type)

        self.diagnostics.append(f"unsupported_stmt:{type(stmt).__name__}:L{stmt.lineno}")
        return lines

    def _emit_if(
        self,
        stmt: ast.If,
        env: dict[str, str],
        indent: int,
        ret_type: str,
        *,
        is_elif: bool,
    ) -> list[str]:
        pad = "    " * indent
        cond = self._emit_expr(stmt.test, env)
        lines = [f"{pad}}} else if {cond} {{" if is_elif else f"{pad}if {cond} {{"]
        for inner in stmt.body:
            lines.extend(self._emit_stmt(inner, dict(env), indent + 1, ret_type))
        if not stmt.orelse:
            lines.append(f"{pad}}}")
            return lines
        if len(stmt.orelse) == 1 and isinstance(stmt.orelse[0], ast.If):
            lines.extend(self._emit_if(stmt.orelse[0], env, indent, ret_type, is_elif=True))
            return lines
        lines.append(f"{pad}}} else {{")
        for inner in stmt.orelse:
            lines.extend(self._emit_stmt(inner, dict(env), indent + 1, ret_type))
        lines.append(f"{pad}}}")
        return lines

    def _emit_for_range(
        self,
        stmt: ast.For,
        env: dict[str, str],
        indent: int,
        ret_type: str,
    ) -> list[str]:
        pad = "    " * indent
        if stmt.orelse:
            self.diagnostics.append(f"unsupported_for_else:L{stmt.lineno}")
            return []
        if not isinstance(stmt.target, ast.Name):
            self.diagnostics.append(f"unsupported_for_target:L{stmt.lineno}")
            return []
        if not (
            isinstance(stmt.iter, ast.Call)
            and isinstance(stmt.iter.func, ast.Name)
            and stmt.iter.func.id == "range"
            and 1 <= len(stmt.iter.args) <= 3
        ):
            self.diagnostics.append(f"unsupported_for_iter:L{stmt.lineno}")
            return []
        if stmt.iter.keywords:
            self.diagnostics.append(f"unsupported_range_kwargs:L{stmt.lineno}")
            return []

        idx_name = stmt.target.id
        bidx = _sanitize_ident(idx_name)
        args = stmt.iter.args
        if len(args) == 1:
            start_expr = "0"
            stop_expr = self._emit_expr(args[0], env)
            step_val: int | None = None
        elif len(args) == 2:
            start_expr = self._emit_expr(args[0], env)
            stop_expr = self._emit_expr(args[1], env)
            step_val = None
        else:
            step_node = args[2]
            if isinstance(step_node, ast.Constant) and type(step_node.value) is int:
                step_val = step_node.value
            elif (
                isinstance(step_node, ast.UnaryOp)
                and isinstance(step_node.op, (ast.UAdd, ast.USub))
                and isinstance(step_node.operand, ast.Constant)
                and type(step_node.operand.value) is int
            ):
                step_val = (
                    -step_node.operand.value
                    if isinstance(step_node.op, ast.USub)
                    else step_node.operand.value
                )
            else:
                self.diagnostics.append(f"unsupported_range_step:dynamic:L{stmt.lineno}")
                return []
            if step_val == 0:
                self.diagnostics.append(f"invalid_range_step:zero:L{stmt.lineno}")
                return []
            start_expr = self._emit_expr(args[0], env)
            stop_expr = self._emit_expr(args[1], env)

        lines: list[str] = []
        loop_env = dict(env)
        loop_env[idx_name] = "i64"
        if step_val is None:
            lines.append(f"{pad}for {bidx} in {start_expr}..{stop_expr} {{")
            for inner in stmt.body:
                lines.extend(self._emit_stmt(inner, loop_env, indent + 1, ret_type))
            lines.append(f"{pad}}}")
        else:
            cmp_op = ">" if step_val < 0 else "<"
            lines.append(f"{pad}let {bidx}: i64 = {start_expr}")
            lines.append(f"{pad}while {bidx} {cmp_op} {stop_expr} {{")
            for inner in stmt.body:
                lines.extend(self._emit_stmt(inner, loop_env, indent + 1, ret_type))
            lines.append(f"{pad}    {bidx} += {step_val}")
            lines.append(f"{pad}}}")
        return lines

    def emit_module(self, tree: ast.Module, module_name: str) -> tuple[str, tuple[str, ...]]:
        out: list[str] = [
            f"// Crystallized from Python module: {_sanitize_comment_line(module_name)}",
            "// Target: Blood v0.0.23 S0 deterministic subset (safe-only)",
            f"namespace {self.namespace}",
            "",
        ]

        consts: list[tuple[str, str, str]] = []
        funcs: list[ast.FunctionDef] = []

        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                funcs.append(node)
            elif isinstance(node, ast.Assign):
                if (
                    len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant)
                ):
                    cname = node.targets[0].id
                    ctype = self._infer_expr_type(node.value, {})
                    if ctype != "()":
                        self._const_types[cname] = ctype
                        consts.append((cname, ctype, self._emit_expr(node.value, {})))
                else:
                    self.diagnostics.append(f"unsupported_module_stmt:Assign:L{node.lineno}")
            elif isinstance(node, ast.AnnAssign):
                if (
                    isinstance(node.target, ast.Name)
                    and node.value is not None
                    and isinstance(node.value, ast.Constant)
                ):
                    cname = node.target.id
                    ctype = _map_annotation(node.annotation) or self._infer_expr_type(
                        node.value, {}
                    )
                    if ctype != "()":
                        self._const_types[cname] = ctype
                        consts.append((cname, ctype, self._emit_expr(node.value, {})))
                else:
                    self.diagnostics.append(f"unsupported_module_stmt:AnnAssign:L{node.lineno}")
            elif isinstance(node, (ast.Import, ast.ImportFrom, ast.Pass)) or (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                continue
            else:
                self.diagnostics.append(
                    f"unsupported_module_stmt:{type(node).__name__}:L{getattr(node, 'lineno', 0)}"
                )

        # Pass 1: register function return types for mutual/forward references.
        for fn in funcs:
            env: dict[str, str] = {}
            for arg in fn.args.args:
                env[arg.arg] = _map_annotation(arg.annotation) or "i64"
            self._fn_return_types[fn.name] = self._infer_return_type(fn, env)

        for cname, ctype, cval in consts:
            out.append(f"pub const {_sanitize_ident(cname)}: {ctype} = {cval}")
        if consts:
            out.append("")

        fn_names: list[str] = []
        for fn in funcs:
            fn_names.append(fn.name)
            fn_lines: list[str] = []
            doc = ast.get_docstring(fn)
            if doc:
                for dline in doc.splitlines():
                    cleaned = _sanitize_comment_line(dline)
                    fn_lines.append(f"/// {cleaned}" if cleaned else "///")

            env = {}
            param_strs: list[str] = []
            param_meta: list[dict[str, str]] = []
            for arg in fn.args.args:
                ptype = _map_annotation(arg.annotation)
                if ptype is None:
                    if arg.annotation is not None:
                        self.diagnostics.append(
                            f"unsupported_annotation:{arg.arg}:L{arg.lineno}"
                        )
                    ptype = "i64"
                env[arg.arg] = ptype
                b_arg = _sanitize_ident(arg.arg)
                param_strs.append(f"{b_arg}: {ptype}")
                param_meta.append(
                    {"name": arg.arg, "blood_name": b_arg, "type": ptype}
                )

            ret_type = self._fn_return_types[fn.name]
            b_fn_name = _sanitize_ident(fn.name)
            fn_lines.append(
                f"pub fn {b_fn_name}({', '.join(param_strs)}) -> {ret_type} {{"
            )
            body_lines: list[str] = []
            for stmt in fn.body:
                body_lines.extend(self._emit_stmt(stmt, env, 1, ret_type))
            if not body_lines:
                if ret_type == "()":
                    body_lines.append("    return")
                else:
                    default = {"i64": "0", "f64": "0.0", "bool": "false", "str": '""'}.get(
                        ret_type, "0"
                    )
                    body_lines.append(f"    return {default}")
            fn_lines.extend(body_lines)
            fn_lines.append("}")
            fn_blood_block = "\n".join(fn_lines) + "\n"
            self.function_signatures.append(
                {
                    "name": fn.name,
                    "blood_name": b_fn_name,
                    "params": param_meta,
                    "return_type": ret_type,
                    "source_sha256": hashlib.sha256(
                        fn_blood_block.encode("utf-8")
                    ).hexdigest(),
                }
            )
            out.extend(fn_lines)
            out.append("")

        source = "\n".join(out).rstrip() + "\n"
        return source, tuple(fn_names)


def verify_blood_source_via_cli(
    blood_source: str,
    *,
    blood_bin: str | Path | None = None,
    timeout_s: float = 15.0,
) -> tuple[bool, str, str]:
    """Verify generated Blood source using ``blood --db <isolated> check <file>``.

    Enforces Blood Guard #1 (isolated ``--db`` per invocation) and Blood Guard #7
    (never invokes ``blood doctor``).
    """
    resolved = _resolve_blood_bin(blood_bin)
    if not resolved:
        return (False, "blood_cli_unavailable", "")

    tmp_dir = Path(tempfile.mkdtemp(prefix="fractalpus_blood_check_"))
    try:
        db_dir = tmp_dir / "db"
        db_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = tmp_dir / "package.blood"
        manifest_path.write_text(
            'Package {\n  name: "crystallized",\n  src: ".",\n  caps: [],\n}\n',
            encoding="utf-8",
            newline="\n",
        )
        src_path = tmp_dir / "crystallized.blood"
        src_path.write_text(blood_source, encoding="utf-8", newline="\n")

        cmd = [resolved, "--db", str(db_dir), "check", str(src_path)]
        proc = subprocess.run(
            cmd,
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        combined = "\n".join(
            part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip()
        )
        if proc.returncode == 0:
            return (True, "verified", combined)
        return (False, "check_failed", combined)
    except subprocess.TimeoutExpired as exc:
        out_parts = [
            p.decode("utf-8", errors="replace") if isinstance(p, bytes) else (p or "")
            for p in (exc.stdout, exc.stderr)
        ]
        combined = "\n".join(p.strip() for p in out_parts if p.strip())
        return (False, "timeout", combined)
    except OSError as exc:
        return (False, "os_error", str(exc))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _emit_provenance_decision(
    *,
    ops_dir: Path | str,
    module_name: str,
    namespace: str,
    function_names: tuple[str, ...],
    source_sha256: str,
    ast_valid: bool,
    cli_status: str,
    diagnostics: tuple[str, ...],
    claimed_state: str,
) -> None:
    try:
        from fractalpus.merkle_provenance.ledger import record_provenance_decision

        record_provenance_decision(
            _ORGAN_ID,
            surface="blood_transpiler",
            event="transpile_python_to_blood",
            consumer=_CONSUMER_ID,
            before="python_s0_candidate",
            after=claimed_state if ast_valid else None,
            ops_dir=Path(ops_dir),
            module_name=module_name,
            namespace=namespace,
            function_count=len(function_names),
            source_sha256=source_sha256,
            ast_valid=ast_valid,
            cli_status=cli_status,
            diagnostic_count=len(diagnostics),
        )
    except Exception:  # noqa: BLE001, S110
        pass


def transpile_python_to_blood(
    python_source: str,
    *,
    module_name: str = "crystallized",
    namespace: str = "fractalpus.crystallized",
    verify_cli: bool = False,
    blood_bin: str | Path | None = None,
    ops_dir: Path | str | None = None,
) -> BloodTranspileResult:
    """AST-validate a pure Python S0 snippet and transpile it to Blood v0.0.23."""
    ns_ok, ns_or_err = _validate_namespace(namespace)
    if not ns_ok:
        diags = (ns_or_err,)
        result = BloodTranspileResult(
            module_name=module_name,
            function_names=(),
            blood_source="",
            source_sha256=hashlib.sha256(b"").hexdigest(),
            ast_valid=False,
            diagnostics=diags,
            verified_by_blood_cli=False,
            cli_status="ast_invalid",
            cli_output="",
            decision_effect=_build_decision_effect("ast_invalid"),
        )
        if ops_dir is not None:
            _emit_provenance_decision(
                ops_dir=ops_dir,
                module_name=module_name,
                namespace=namespace,
                function_names=(),
                source_sha256=result.source_sha256,
                ast_valid=False,
                cli_status="ast_invalid",
                diagnostics=diags,
                claimed_state="ast_invalid",
            )
        return result

    try:
        tree = ast.parse(python_source)
    except SyntaxError as exc:
        lineno = exc.lineno or 0
        diags = (f"syntax_error:L{lineno}:{exc.msg}",)
        result = BloodTranspileResult(
            module_name=module_name,
            function_names=(),
            blood_source="",
            source_sha256=hashlib.sha256(b"").hexdigest(),
            ast_valid=False,
            diagnostics=diags,
            verified_by_blood_cli=False,
            cli_status="ast_invalid",
            cli_output="",
            decision_effect=_build_decision_effect("ast_invalid"),
        )
        if ops_dir is not None:
            _emit_provenance_decision(
                ops_dir=ops_dir,
                module_name=module_name,
                namespace=ns_or_err,
                function_names=(),
                source_sha256=result.source_sha256,
                ast_valid=False,
                cli_status="ast_invalid",
                diagnostics=diags,
                claimed_state="ast_invalid",
            )
        return result

    s0_diags = _validate_s0_tree(python_source, tree)
    if s0_diags:
        diags = tuple(s0_diags)
        result = BloodTranspileResult(
            module_name=module_name,
            function_names=(),
            blood_source="",
            source_sha256=hashlib.sha256(b"").hexdigest(),
            ast_valid=False,
            diagnostics=diags,
            verified_by_blood_cli=False,
            cli_status="ast_invalid",
            cli_output="",
            decision_effect=_build_decision_effect("ast_invalid"),
        )
        if ops_dir is not None:
            _emit_provenance_decision(
                ops_dir=ops_dir,
                module_name=module_name,
                namespace=ns_or_err,
                function_names=(),
                source_sha256=result.source_sha256,
                ast_valid=False,
                cli_status="ast_invalid",
                diagnostics=diags,
                claimed_state="ast_invalid",
            )
        return result

    emitter = _BloodEmitter(ns_or_err)
    blood_source, fn_names = emitter.emit_module(tree, module_name)

    if _UNSAFE_RE.search(blood_source):
        emitter.diagnostics.append("forbidden_token:std.Unsafe:emitted")

    emit_diags = tuple(sorted(set(emitter.diagnostics)))
    ast_valid = len(emit_diags) == 0
    if not ast_valid:
        blood_source = ""
        fn_names = ()
        fn_signatures: tuple[dict[str, Any], ...] = ()
        crate_manifest = ""
    else:
        fn_signatures = tuple(emitter.function_signatures)
        crate_manifest = (
            f'Package {{\n  name: "{_sanitize_ident(module_name)}",\n'
            '  src: ".",\n  caps: [],\n}\n'
        )
    source_sha256 = hashlib.sha256(blood_source.encode("utf-8")).hexdigest()

    if not ast_valid:
        verified = False
        cli_status = "ast_invalid"
        cli_output = ""
        claimed_state = "ast_invalid"
    elif verify_cli:
        verified, cli_status, cli_output = verify_blood_source_via_cli(
            blood_source,
            blood_bin=blood_bin,
        )
        claimed_state = "verified" if verified else cli_status
    else:
        verified = False
        cli_status = "skipped"
        cli_output = ""
        claimed_state = "transpiled"

    result = BloodTranspileResult(
        module_name=module_name,
        function_names=fn_names,
        blood_source=blood_source,
        source_sha256=source_sha256,
        ast_valid=ast_valid,
        diagnostics=emit_diags,
        verified_by_blood_cli=verified,
        cli_status=cli_status,
        cli_output=cli_output,
        decision_effect=_build_decision_effect(claimed_state),
        function_signatures=fn_signatures,
        crate_manifest=crate_manifest,
    )
    if ops_dir is not None:
        _emit_provenance_decision(
            ops_dir=ops_dir,
            module_name=module_name,
            namespace=ns_or_err,
            function_names=fn_names,
            source_sha256=source_sha256,
            ast_valid=ast_valid,
            cli_status=cli_status,
            diagnostics=emit_diags,
            claimed_state=claimed_state,
        )
    return result
