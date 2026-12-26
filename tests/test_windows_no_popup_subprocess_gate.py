"""Permanent AST gate, helper contract, and behavioral smoke tests for silent Windows subprocesses."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

WIN32_CREATE_NO_WINDOW = 0x08000000
WIN32_DETACHED_PROCESS = 0x00000008
WIN32_CREATE_NEW_CONSOLE = 0x00000010
WIN32_CREATE_NEW_PROCESS_GROUP = 0x00000200
WIN32_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

SCOPE_TARGETS: tuple[str, ...] = (
    "fractalpus/autopilot/",
    "fractalpus/hook_isolation_canary.py",
    "fractalpus/bus/",
    "fractalpus/bus_cells/",
    "fractalpus/comms/",
    "fractalpus/native_cutover/",
    "fractalpus/consolidation/sleep_engine.py",
    "fractalpus/worktree_ops.py",
    "fractalpus/supervisor/",
    "fractalpus/board_cells/",
    "fractalpus/vitals/",
    "fractalpus/doctor.py",
    "fractalpus/capability_discovery.py",
    "fractalpus/smartscripts/",
    "scripts/invoke_astra_portable.py",
)

_SUBPROCESS_CALL_NAMES = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_ASYNCIO_SUBPROCESS_NAMES = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
_OS_FORBIDDEN_NAMES = frozenset({"system", "popen"})
_SILENT_HELPER_NAMES = frozenset({
    "windows_silent_subprocess_kwargs",
    "_windows_silent_subprocess_kwargs",
    "_silent_subprocess_kwargs",
})
_CONFLICTING_FLAGS = frozenset({"DETACHED_PROCESS", "CREATE_NEW_CONSOLE"})


# ---------------------------------------------------------------------------
# AST Gate implementation (strict lexical scope, alias & flag tracking)
# ---------------------------------------------------------------------------


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _contains_name_matching(node: ast.AST, predicate: Any) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and predicate(child.id):
            return True
        if isinstance(child, ast.Attribute) and predicate(child.attr):
            return True
    return False


def _flag_tags_from_ident(ident: str) -> set[str]:
    tags: set[str] = set()
    if "CREATE_NO_WINDOW" in ident:
        tags.add("CREATE_NO_WINDOW")
    if "DETACHED_PROCESS" in ident:
        tags.add("DETACHED_PROCESS")
    if "CREATE_NEW_CONSOLE" in ident:
        tags.add("CREATE_NEW_CONSOLE")
    return tags


def _flag_tags_from_int(val: int) -> set[str]:
    tags: set[str] = set()
    if val & WIN32_CREATE_NO_WINDOW:
        tags.add("CREATE_NO_WINDOW")
    if val & WIN32_DETACHED_PROCESS:
        tags.add("DETACHED_PROCESS")
    if val & WIN32_CREATE_NEW_CONSOLE:
        tags.add("CREATE_NEW_CONSOLE")
    return tags


def _eval_const_int(expr: ast.AST) -> int | None:
    """Evaluate a pure constant integer expression (including shifts and bitwise ops)."""
    if isinstance(expr, ast.Constant):
        if isinstance(expr.value, int) and not isinstance(expr.value, bool):
            return expr.value
        return None
    if isinstance(expr, ast.UnaryOp):
        val = _eval_const_int(expr.operand)
        if val is None:
            return None
        if isinstance(expr.op, ast.UAdd):
            return +val
        if isinstance(expr.op, ast.USub):
            return -val
        if isinstance(expr.op, ast.Invert):
            return ~val
        return None
    if isinstance(expr, ast.BinOp):
        left = _eval_const_int(expr.left)
        right = _eval_const_int(expr.right)
        if left is None or right is None:
            return None
        if isinstance(expr.op, ast.BitOr):
            return left | right
        if isinstance(expr.op, ast.BitAnd):
            return left & right
        if isinstance(expr.op, ast.BitXor):
            return left ^ right
        if isinstance(expr.op, ast.LShift) and 0 <= right <= 64:
            return left << right
        if isinstance(expr.op, ast.RShift) and 0 <= right <= 64:
            return left >> right
        if isinstance(expr.op, ast.Add):
            return left + right
        if isinstance(expr.op, ast.Sub):
            return left - right
        if isinstance(expr.op, ast.Mult):
            return left * right
    return None


def _resolve_flag_tags(expr: ast.AST, flag_bindings: dict[str, set[str]]) -> set[str]:
    """Resolve known Win32 console creation flag tags referenced by an expression."""
    const_val = _eval_const_int(expr)
    if const_val is not None:
        return _flag_tags_from_int(const_val)
    if isinstance(expr, ast.Name):
        if expr.id in flag_bindings:
            return set(flag_bindings[expr.id])
        return _flag_tags_from_ident(expr.id)
    if isinstance(expr, ast.Attribute):
        return _flag_tags_from_ident(expr.attr)
    if isinstance(expr, ast.Constant):
        return set()
    if isinstance(expr, ast.BinOp):
        if isinstance(expr.op, ast.BitOr):
            return _resolve_flag_tags(expr.left, flag_bindings) | _resolve_flag_tags(
                expr.right, flag_bindings
            )
        if isinstance(expr.op, ast.BitAnd):
            if isinstance(expr.right, ast.UnaryOp) and isinstance(expr.right.op, ast.Invert):
                return _resolve_flag_tags(expr.left, flag_bindings) - _resolve_flag_tags(
                    expr.right.operand, flag_bindings
                )
            if isinstance(expr.left, ast.UnaryOp) and isinstance(expr.left.op, ast.Invert):
                return _resolve_flag_tags(expr.right, flag_bindings) - _resolve_flag_tags(
                    expr.left.operand, flag_bindings
                )
            return _resolve_flag_tags(expr.left, flag_bindings) & _resolve_flag_tags(
                expr.right, flag_bindings
            )
        return set()
    if isinstance(expr, ast.IfExp):
        body_tags = _resolve_flag_tags(expr.body, flag_bindings)
        orelse_tags = _resolve_flag_tags(expr.orelse, flag_bindings)
        # Preserve CREATE_NO_WINDOW only when guaranteed on both branches,
        # and propagate any conflicting flag present on either branch.
        guaranteed = body_tags & orelse_tags
        conflicts = (body_tags | orelse_tags) & _CONFLICTING_FLAGS
        return guaranteed | conflicts
    if isinstance(expr, ast.Call):
        fn = _dotted_name(expr.func)
        if fn == "int" and expr.args:
            return _resolve_flag_tags(expr.args[0], flag_bindings)
        if fn == "getattr" and len(expr.args) >= 2:
            tags: set[str] = set()
            attr_arg = expr.args[1]
            if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
                tags.update(_flag_tags_from_ident(attr_arg.value))
            if len(expr.args) >= 3:
                tags.update(_resolve_flag_tags(expr.args[2], flag_bindings))
            return tags
        return set()
    return set()


def _has_conflicting_flags(tags: set[str]) -> bool:
    return "CREATE_NO_WINDOW" in tags and bool(tags & _CONFLICTING_FLAGS)


def _platform_comparison(test: ast.AST) -> str | None:
    """Return ``'win32'`` if ``test`` guards Windows, ``'non_win32'`` if it guards non-Windows."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    op = test.ops[0]
    if not isinstance(op, (ast.Eq, ast.NotEq)):
        return None
    left_name = _dotted_name(test.left)
    right_name = _dotted_name(test.comparators[0])
    left_const = test.left.value if isinstance(test.left, ast.Constant) else None
    right_const = (
        test.comparators[0].value if isinstance(test.comparators[0], ast.Constant) else None
    )

    is_win_test = (
        (left_name in {"target_platform", "platform", "sys.platform"} and right_const == "win32")
        or (right_name in {"target_platform", "platform", "sys.platform"} and left_const == "win32")
        or (left_name == "os.name" and right_const == "nt")
        or (right_name == "os.name" and left_const == "nt")
    )
    if not is_win_test:
        return None
    return "win32" if isinstance(op, ast.Eq) else "non_win32"


def _stmt_always_terminates(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.Return, ast.Raise)):
        return True
    if isinstance(stmt, ast.If):
        return (
            bool(stmt.orelse)
            and _block_always_terminates(stmt.body)
            and _block_always_terminates(stmt.orelse)
        )
    if isinstance(stmt, ast.Try):
        if _block_always_terminates(stmt.finalbody):
            return True
        try_done = _block_always_terminates(stmt.body) or _block_always_terminates(stmt.orelse)
        return try_done and all(_block_always_terminates(h.body) for h in stmt.handlers)
    # Note: ast.With / ast.AsyncWith are NOT guaranteed to terminate because __exit__
    # (e.g. contextlib.suppress) may swallow exceptions raised inside the body.
    return False


def _block_always_terminates(stmts: list[ast.stmt]) -> bool:
    return any(_stmt_always_terminates(stmt) for stmt in stmts)


def _collect_silent_helpers(tree: ast.Module) -> set[str]:
    """Collect module-level silent helper definitions and imports (never sibling-function locals)."""
    helpers = set(_SILENT_HELPER_NAMES)

    def _visit_module_stmts(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in _SILENT_HELPER_NAMES:
                    helpers.add(node.name)
                elif any(
                    isinstance(sub, ast.Constant) and sub.value == "CREATE_NO_WINDOW"
                    for sub in ast.walk(node)
                ) or _contains_name_matching(
                    node,
                    lambda ident: ident in _SILENT_HELPER_NAMES or "CREATE_NO_WINDOW" in ident,
                ):
                    if "silent" in node.name and "kwargs" in node.name:
                        helpers.add(node.name)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in _SILENT_HELPER_NAMES or (
                        "silent" in alias.name and "kwargs" in alias.name
                    ):
                        helpers.add(alias.asname or alias.name)
            elif isinstance(node, ast.Try):
                _visit_module_stmts(node.body)
                for h in node.handlers:
                    _visit_module_stmts(h.body)
                _visit_module_stmts(node.orelse)
                _visit_module_stmts(node.finalbody)
            elif isinstance(node, ast.If):
                _visit_module_stmts(node.body)
                _visit_module_stmts(node.orelse)

    _visit_module_stmts(tree.body)
    return helpers


def _extract_target_names(target: ast.AST) -> set[str]:
    """Extract all variable names bound by an assignment/loop/comprehension target."""
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_extract_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.update(_extract_target_names(target.value))
    return names


def _collect_local_assigned_names(stmts: list[ast.stmt]) -> set[str]:
    """Collect names assigned directly inside a function body (excluding nested defs/classes)."""
    names: set[str] = set()

    def _visit_target(target: ast.AST) -> None:
        names.update(_extract_target_names(target))

    def _visit_stmt(stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(stmt.name)
            return
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                _visit_target(t)
        elif isinstance(stmt, ast.AnnAssign):
            _visit_target(stmt.target)
        elif isinstance(stmt, ast.AugAssign):
            _visit_target(stmt.target)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            _visit_target(stmt.target)
            for s in (*stmt.body, *stmt.orelse):
                _visit_stmt(s)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    _visit_target(item.optional_vars)
            for s in stmt.body:
                _visit_stmt(s)
        elif isinstance(stmt, ast.If):
            for s in (*stmt.body, *stmt.orelse):
                _visit_stmt(s)
        elif isinstance(stmt, ast.While):
            for s in (*stmt.body, *stmt.orelse):
                _visit_stmt(s)
        elif isinstance(stmt, ast.Try):
            for s in (*stmt.body, *stmt.orelse, *stmt.finalbody):
                _visit_stmt(s)
            for h in stmt.handlers:
                if h.name:
                    names.add(h.name)
                for s in h.body:
                    _visit_stmt(s)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                names.add(bound)

    for s in stmts:
        _visit_stmt(s)
    return names


def _collect_func_param_names(args: ast.arguments) -> set[str]:
    names: set[str] = set()
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        names.add(arg.arg)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


@dataclass
class _ScopeEnv:
    silent_vars: set[str] = field(default_factory=set)
    flag_bindings: dict[str, set[str]] = field(default_factory=dict)
    module_aliases: dict[str, set[str]] = field(
        default_factory=lambda: {
            "subprocess": {"subprocess"},
            "os": {"os"},
            "asyncio": {"asyncio"},
        }
    )
    direct_call_aliases: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    silent_helpers: set[str] = field(default_factory=set)
    in_non_win32_path: bool = False

    def copy(self) -> "_ScopeEnv":
        return _ScopeEnv(
            silent_vars=set(self.silent_vars),
            flag_bindings={k: set(v) for k, v in self.flag_bindings.items()},
            module_aliases={k: set(v) for k, v in self.module_aliases.items()},
            direct_call_aliases={k: set(v) for k, v in self.direct_call_aliases.items()},
            silent_helpers=set(self.silent_helpers),
            in_non_win32_path=self.in_non_win32_path,
        )


def _merge_branch_envs(envs: list[_ScopeEnv]) -> _ScopeEnv:
    """Conservatively merge non-terminating branch environments."""
    assert envs
    merged = envs[0].copy()
    for other in envs[1:]:
        merged.silent_vars &= other.silent_vars
        merged.silent_helpers &= other.silent_helpers
        merged.in_non_win32_path = merged.in_non_win32_path and other.in_non_win32_path
        for alias, targets in other.module_aliases.items():
            merged.module_aliases.setdefault(alias, set()).update(targets)
        for alias, targets in other.direct_call_aliases.items():
            merged.direct_call_aliases.setdefault(alias, set()).update(targets)
        all_keys = set(merged.flag_bindings) | set(other.flag_bindings)
        new_flags: dict[str, set[str]] = {}
        for key in all_keys:
            a = (
                merged.flag_bindings[key]
                if key in merged.flag_bindings
                else _flag_tags_from_ident(key)
            )
            b = (
                other.flag_bindings[key]
                if key in other.flag_bindings
                else _flag_tags_from_ident(key)
            )
            # Keep CREATE_NO_WINDOW only if guaranteed on all paths; keep any conflict from any path.
            combined = (a & b) | ((a | b) & _CONFLICTING_FLAGS)
            new_flags[key] = combined
        merged.flag_bindings = new_flags
    return merged


def _calls_silent_helper(node: ast.AST, silent_helpers: set[str]) -> bool:
    if isinstance(node, ast.Call):
        fn_name = _dotted_name(node.func)
        if fn_name is not None:
            leaf = fn_name.split(".")[-1]
            if leaf in silent_helpers:
                return True
        if fn_name == "dict" and len(node.args) == 1:
            return _calls_silent_helper(node.args[0], silent_helpers)
    return False


def _is_silent_kwargs_expr(expr: ast.AST, env: _ScopeEnv) -> bool:
    if _calls_silent_helper(expr, env.silent_helpers):
        return True
    if isinstance(expr, ast.Name) and expr.id in env.silent_vars:
        return True
    if isinstance(expr, ast.Call):
        fn = _dotted_name(expr.func)
        if fn == "dict" and len(expr.args) == 1:
            if _is_silent_kwargs_expr(expr.args[0], env):
                return True
        if (
            isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "copy"
            and isinstance(expr.func.value, ast.Name)
            and expr.func.value.id in env.silent_vars
        ):
            return True
    if isinstance(expr, ast.Dict):
        is_silent = False
        for k, v in zip(expr.keys, expr.values):
            if k is None:
                # Later unpacks override earlier keys; only keep silent if this unpack is silent.
                is_silent = _is_silent_kwargs_expr(v, env)
            elif isinstance(k, ast.Constant) and k.value == "creationflags":
                tags = _resolve_flag_tags(v, env.flag_bindings)
                is_silent = "CREATE_NO_WINDOW" in tags and not (tags & _CONFLICTING_FLAGS)
        return is_silent
    if isinstance(expr, ast.IfExp):
        return _is_silent_kwargs_expr(expr.body, env) and _is_silent_kwargs_expr(expr.orelse, env)
    return False


def _resolve_target_calls(func: ast.AST, env: _ScopeEnv) -> set[tuple[str, str]]:
    if isinstance(func, ast.Name):
        return set(env.direct_call_aliases.get(func.id, set()))
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        mods = env.module_aliases.get(func.value.id)
        if mods:
            return {(mod, func.attr) for mod in mods}
    return set()


def _extract_iterable_aliases(
    iter_expr: ast.AST, env: _ScopeEnv
) -> tuple[set[str], set[tuple[str, str]]]:
    """Extract known module or direct-call aliases yielded by a literal iterable expression."""
    elements: list[ast.AST] = []
    if isinstance(iter_expr, (ast.List, ast.Tuple, ast.Set)):
        elements.extend(iter_expr.elts)
    elif (
        isinstance(iter_expr, ast.Call)
        and isinstance(iter_expr.func, ast.Attribute)
        and iter_expr.func.attr == "values"
        and isinstance(iter_expr.func.value, ast.Dict)
    ):
        elements.extend(iter_expr.func.value.values)

    mod_targets: set[str] = set()
    call_targets: set[tuple[str, str]] = set()
    for elt in elements:
        if isinstance(elt, ast.Name) and elt.id in env.module_aliases:
            mod_targets.update(env.module_aliases[elt.id])
        call_targets.update(_resolve_target_calls(elt, env))
    return mod_targets, call_targets


def _is_allowed_non_win32_daemon_call(
    call: ast.Call,
    *,
    rel_path: str,
    current_func: str | None,
    env: _ScopeEnv,
) -> bool:
    """Allow explicit non-win32 ``start_new_session=True, creationflags=0`` in daemon_supervisor."""
    if not rel_path.endswith("daemon_supervisor.py"):
        return False
    if current_func != "_spawn_background_daemon":
        return False
    if not env.in_non_win32_path:
        return False
    has_start_new_session = any(
        kw.arg == "start_new_session"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is True
        for kw in call.keywords
    )
    has_zero_flags = any(
        kw.arg == "creationflags"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value == 0
        for kw in call.keywords
    )
    return has_start_new_session and has_zero_flags


def _call_has_silent_kwargs(call: ast.Call, env: _ScopeEnv) -> bool:
    has_silent = False
    for kw in call.keywords:
        if kw.arg == "creationflags":
            tags = _resolve_flag_tags(kw.value, env.flag_bindings)
            if "CREATE_NO_WINDOW" in tags and not (tags & _CONFLICTING_FLAGS):
                has_silent = True
            else:
                return False
        elif kw.arg is None:
            if _is_silent_kwargs_expr(kw.value, env):
                has_silent = True
    return has_silent


def scan_source_for_subprocess_violations(source: str, *, rel_path: str = "<snippet>") -> list[str]:
    """Return a list of human-readable AST gate violations for a Python source string."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []
    reported_conflict_lines: set[int] = set()
    silent_helpers = _collect_silent_helpers(tree)

    def _report_conflict(lineno: int, tags: set[str]) -> None:
        if lineno in reported_conflict_lines:
            return
        reported_conflict_lines.add(lineno)
        bad = sorted(tags & _CONFLICTING_FLAGS)
        bad_str = "/".join(bad) if bad else "DETACHED_PROCESS"
        violations.append(
            f"{rel_path}:{lineno}: combines {bad_str} and CREATE_NO_WINDOW in bitwise OR"
        )

    def _inspect_expr(
        expr: ast.AST | None,
        env: _ScopeEnv,
        *,
        current_func: str | None,
        enclosing_non_class_env: _ScopeEnv | None = None,
    ) -> None:
        if expr is None:
            return
        if isinstance(expr, ast.Lambda):
            for default in (*expr.args.defaults, *expr.args.kw_defaults):
                _inspect_expr(
                    default,
                    env,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
            base_env = enclosing_non_class_env if enclosing_non_class_env is not None else env
            lambda_env = base_env.copy()
            for pname in _collect_func_param_names(expr.args):
                lambda_env.silent_vars.discard(pname)
                lambda_env.silent_helpers.discard(pname)
                lambda_env.flag_bindings[pname] = set()
                lambda_env.module_aliases.pop(pname, None)
                lambda_env.direct_call_aliases.pop(pname, None)
            _inspect_expr(
                expr.body,
                lambda_env,
                current_func=current_func,
                enclosing_non_class_env=None,
            )
            return
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # In Python 3, comprehensions execute in their own function-like scope whose
            # enclosing lexical scope is the nearest non-class scope, except that the
            # outermost generator's iterable is evaluated in the immediate enclosing scope.
            comp_base = enclosing_non_class_env if enclosing_non_class_env is not None else env
            comp_env = comp_base.copy()
            for idx, gen in enumerate(expr.generators):
                iter_env = env if idx == 0 else comp_env
                iter_non_class = enclosing_non_class_env if idx == 0 else None
                _inspect_expr(
                    gen.iter,
                    iter_env,
                    current_func=current_func,
                    enclosing_non_class_env=iter_non_class,
                )
                propagated_mods: set[str] = set()
                propagated_calls: set[tuple[str, str]] = set()
                if isinstance(gen.target, ast.Name):
                    propagated_mods, propagated_calls = _extract_iterable_aliases(
                        gen.iter, iter_env
                    )
                for name in _extract_target_names(gen.target):
                    comp_env.silent_vars.discard(name)
                    comp_env.silent_helpers.discard(name)
                    comp_env.flag_bindings[name] = set()
                    comp_env.module_aliases.pop(name, None)
                    comp_env.direct_call_aliases.pop(name, None)
                if isinstance(gen.target, ast.Name):
                    if propagated_mods:
                        comp_env.module_aliases[gen.target.id] = propagated_mods
                    if propagated_calls:
                        comp_env.direct_call_aliases[gen.target.id] = propagated_calls
                for if_expr in gen.ifs:
                    _inspect_expr(
                        if_expr,
                        comp_env,
                        current_func=current_func,
                        enclosing_non_class_env=None,
                    )
            if isinstance(expr, ast.DictComp):
                _inspect_expr(
                    expr.key,
                    comp_env,
                    current_func=current_func,
                    enclosing_non_class_env=None,
                )
                _inspect_expr(
                    expr.value,
                    comp_env,
                    current_func=current_func,
                    enclosing_non_class_env=None,
                )
            else:
                _inspect_expr(
                    expr.elt,
                    comp_env,
                    current_func=current_func,
                    enclosing_non_class_env=None,
                )
            return
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
            tags = _resolve_flag_tags(expr, env.flag_bindings)
            if _has_conflicting_flags(tags):
                _report_conflict(expr.lineno, tags)
        if isinstance(expr, ast.Call):
            for mod, fn in sorted(_resolve_target_calls(expr.func, env)):
                if mod == "os" and fn in _OS_FORBIDDEN_NAMES:
                    violations.append(f"{rel_path}:{expr.lineno}: forbidden os.{fn}(...) call")
                elif mod == "asyncio" and fn in _ASYNCIO_SUBPROCESS_NAMES:
                    if not _call_has_silent_kwargs(expr, env):
                        violations.append(
                            f"{rel_path}:{expr.lineno}: asyncio.{fn}(...) missing silent creationflags / windows_silent_subprocess_kwargs"
                        )
                elif mod == "subprocess" and fn in _SUBPROCESS_CALL_NAMES:
                    for kw in expr.keywords:
                        if kw.arg == "creationflags":
                            tags = _resolve_flag_tags(kw.value, env.flag_bindings)
                            if _has_conflicting_flags(tags):
                                _report_conflict(expr.lineno, tags)
                    if not _call_has_silent_kwargs(
                        expr, env
                    ) and not _is_allowed_non_win32_daemon_call(
                        expr,
                        rel_path=rel_path,
                        current_func=current_func,
                        env=env,
                    ):
                        violations.append(
                            f"{rel_path}:{expr.lineno}: subprocess.{fn}(...) missing silent creationflags / windows_silent_subprocess_kwargs"
                        )
        for child in ast.iter_child_nodes(expr):
            _inspect_expr(
                child,
                env,
                current_func=current_func,
                enclosing_non_class_env=enclosing_non_class_env,
            )

    def _apply_import(stmt: ast.Import | ast.ImportFrom, env: _ScopeEnv) -> None:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name
                if alias.name in {"subprocess", "os", "asyncio"}:
                    env.module_aliases[bound] = {alias.name}
                    env.direct_call_aliases.pop(bound, None)
                else:
                    env.module_aliases.pop(bound, None)
                    env.direct_call_aliases.pop(bound, None)
        else:
            mod = stmt.module or ""
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                if mod == "subprocess":
                    if alias.name in _SUBPROCESS_CALL_NAMES:
                        env.direct_call_aliases[bound] = {("subprocess", alias.name)}
                    tags = _flag_tags_from_ident(alias.name)
                    if tags:
                        env.flag_bindings[bound] = tags
                elif mod == "os" and alias.name in _OS_FORBIDDEN_NAMES:
                    env.direct_call_aliases[bound] = {("os", alias.name)}
                elif mod == "asyncio" and alias.name in _ASYNCIO_SUBPROCESS_NAMES:
                    env.direct_call_aliases[bound] = {("asyncio", alias.name)}
                elif alias.name in _SILENT_HELPER_NAMES or (
                    "silent" in alias.name and "kwargs" in alias.name
                ):
                    env.silent_helpers.add(bound)
                else:
                    tags = _flag_tags_from_ident(alias.name)
                    if tags:
                        env.flag_bindings[bound] = tags

    def _apply_assign_target(target: ast.AST, rhs: ast.AST, env: _ScopeEnv) -> None:
        if isinstance(target, ast.Name):
            env.silent_helpers.discard(target.id)
            if _is_silent_kwargs_expr(rhs, env):
                env.silent_vars.add(target.id)
            else:
                env.silent_vars.discard(target.id)
            tags = _resolve_flag_tags(rhs, env.flag_bindings)
            # Only clear identifier-derived conflict tags when RHS is a proven constant int;
            # never infer CREATE_NO_WINDOW from an unknown RHS or proven zero.
            if not tags and _eval_const_int(rhs) is None:
                tags = _flag_tags_from_ident(target.id) & _CONFLICTING_FLAGS
            env.flag_bindings[target.id] = tags
            if isinstance(rhs, ast.Name) and rhs.id in env.module_aliases:
                env.module_aliases[target.id] = set(env.module_aliases[rhs.id])
            else:
                env.module_aliases.pop(target.id, None)
            rhs_calls = _resolve_target_calls(rhs, env)
            if rhs_calls:
                env.direct_call_aliases[target.id] = rhs_calls
            else:
                env.direct_call_aliases.pop(target.id, None)
        elif (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and isinstance(target.slice, ast.Constant)
            and target.slice.value == "creationflags"
        ):
            tags = _resolve_flag_tags(rhs, env.flag_bindings)
            if "CREATE_NO_WINDOW" in tags and not (tags & _CONFLICTING_FLAGS):
                env.silent_vars.add(target.value.id)
            else:
                env.silent_vars.discard(target.value.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for name in _extract_target_names(target):
                env.silent_helpers.discard(name)
                env.silent_vars.discard(name)
                env.flag_bindings[name] = set()

    def _apply_mutation_call(call: ast.Call, env: _ScopeEnv) -> None:
        if not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)):
            return
        var_name = call.func.value.id
        method = call.func.attr
        if method == "update":
            made_silent = False
            clears_flags = False
            for arg in call.args:
                if _is_silent_kwargs_expr(arg, env):
                    made_silent = True
                elif isinstance(arg, ast.Dict):
                    for k, v in zip(arg.keys, arg.values):
                        if k is None:
                            if _is_silent_kwargs_expr(v, env):
                                made_silent = True
                            else:
                                clears_flags = True
                        elif isinstance(k, ast.Constant) and k.value == "creationflags":
                            tags = _resolve_flag_tags(v, env.flag_bindings)
                            if "CREATE_NO_WINDOW" in tags and not (tags & _CONFLICTING_FLAGS):
                                made_silent = True
                            else:
                                clears_flags = True
                else:
                    # Unknown dict passed to .update(...) may overwrite creationflags.
                    clears_flags = True
            for kw in call.keywords:
                if kw.arg == "creationflags":
                    tags = _resolve_flag_tags(kw.value, env.flag_bindings)
                    if "CREATE_NO_WINDOW" in tags and not (tags & _CONFLICTING_FLAGS):
                        made_silent = True
                    else:
                        clears_flags = True
            if clears_flags:
                env.silent_vars.discard(var_name)
            elif made_silent:
                env.silent_vars.add(var_name)
        elif method == "clear":
            env.silent_vars.discard(var_name)
        elif method == "pop" and call.args:
            first = call.args[0]
            if isinstance(first, ast.Constant) and first.value == "creationflags":
                env.silent_vars.discard(var_name)

    def _walk_block(
        stmts: list[ast.stmt],
        env: _ScopeEnv,
        *,
        current_func: str | None,
        enclosing_non_class_env: _ScopeEnv | None = None,
    ) -> _ScopeEnv:
        cur = env.copy()
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                _apply_import(stmt, cur)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _inspect_expr(
                        dec,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                for default in (*stmt.args.defaults, *stmt.args.kw_defaults):
                    _inspect_expr(
                        default,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                # Python class bodies do not form enclosing lexical scopes for methods;
                # resolve method bodies against the enclosing non-class environment.
                base_env = (
                    enclosing_non_class_env if enclosing_non_class_env is not None else cur
                )
                fn_env = base_env.copy()
                # Strict lexical scope: shadow parameters and all function-local assignments;
                # never leak function-local bindings back into enclosing scope.
                shadowed = _collect_func_param_names(stmt.args) | _collect_local_assigned_names(
                    stmt.body
                )
                for name in shadowed:
                    fn_env.silent_vars.discard(name)
                    fn_env.silent_helpers.discard(name)
                    fn_env.flag_bindings[name] = set()
                    fn_env.module_aliases.pop(name, None)
                    fn_env.direct_call_aliases.pop(name, None)
                fn_env.in_non_win32_path = False
                _walk_block(
                    stmt.body,
                    fn_env,
                    current_func=stmt.name,
                    enclosing_non_class_env=None,
                )
            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _inspect_expr(
                        dec,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                for base in stmt.bases:
                    _inspect_expr(
                        base,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                for kw in stmt.keywords:
                    _inspect_expr(
                        kw.value,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                outer_non_class = (
                    enclosing_non_class_env.copy()
                    if enclosing_non_class_env is not None
                    else cur.copy()
                )
                # Nested classes do not inherit enclosing class-body locals; start from
                # the enclosing non-class environment.
                cls_env = outer_non_class.copy()
                cls_env.in_non_win32_path = False
                _walk_block(
                    stmt.body,
                    cls_env,
                    current_func=current_func,
                    enclosing_non_class_env=outer_non_class,
                )
            elif isinstance(stmt, ast.Assign):
                _inspect_expr(
                    stmt.value,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                for target in stmt.targets:
                    _inspect_expr(
                        target,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                for target in stmt.targets:
                    _apply_assign_target(target, stmt.value, cur)
            elif isinstance(stmt, ast.AnnAssign):
                _inspect_expr(
                    stmt.value,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                _inspect_expr(
                    stmt.target,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                _inspect_expr(
                    stmt.annotation,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                if stmt.value is not None:
                    _apply_assign_target(stmt.target, stmt.value, cur)
                elif isinstance(stmt.target, ast.Name):
                    cur.silent_helpers.discard(stmt.target.id)
                    cur.silent_vars.discard(stmt.target.id)
                    cur.flag_bindings[stmt.target.id] = set()
            elif isinstance(stmt, ast.AugAssign):
                _inspect_expr(
                    stmt.value,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                _inspect_expr(
                    stmt.target,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                if isinstance(stmt.target, ast.Name):
                    cur.silent_helpers.discard(stmt.target.id)
                    cur.silent_vars.discard(stmt.target.id)
                    base_tags = (
                        set(cur.flag_bindings[stmt.target.id])
                        if stmt.target.id in cur.flag_bindings
                        else _flag_tags_from_ident(stmt.target.id)
                    )
                    if isinstance(stmt.op, ast.BitOr):
                        combined = base_tags | _resolve_flag_tags(stmt.value, cur.flag_bindings)
                        if _has_conflicting_flags(combined):
                            _report_conflict(stmt.lineno, combined)
                        cur.flag_bindings[stmt.target.id] = combined
                    elif isinstance(stmt.op, ast.BitAnd) and isinstance(stmt.value, ast.UnaryOp) and isinstance(
                        stmt.value.op, ast.Invert
                    ):
                        remaining = base_tags - _resolve_flag_tags(
                            stmt.value.operand, cur.flag_bindings
                        )
                        cur.flag_bindings[stmt.target.id] = remaining
                    else:
                        cur.flag_bindings[stmt.target.id] = set()
                elif (
                    isinstance(stmt.target, ast.Subscript)
                    and isinstance(stmt.target.value, ast.Name)
                    and isinstance(stmt.target.slice, ast.Constant)
                    and stmt.target.slice.value == "creationflags"
                ):
                    var_name = stmt.target.value.id
                    rhs_tags = _resolve_flag_tags(stmt.value, cur.flag_bindings)
                    if isinstance(stmt.op, ast.BitOr):
                        if rhs_tags & _CONFLICTING_FLAGS:
                            if var_name in cur.silent_vars:
                                _report_conflict(stmt.lineno, rhs_tags | {"CREATE_NO_WINDOW"})
                            cur.silent_vars.discard(var_name)
                        elif "CREATE_NO_WINDOW" in rhs_tags:
                            cur.silent_vars.add(var_name)
                    else:
                        cur.silent_vars.discard(var_name)
            elif isinstance(stmt, ast.Expr):
                _inspect_expr(
                    stmt.value,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                if isinstance(stmt.value, ast.Call):
                    _apply_mutation_call(stmt.value, cur)
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    _inspect_expr(
                        target,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                    if isinstance(target, ast.Name):
                        cur.silent_helpers.discard(target.id)
                        cur.silent_vars.discard(target.id)
                        cur.flag_bindings[target.id] = set()
                    elif (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "creationflags"
                    ):
                        cur.silent_vars.discard(target.value.id)
            elif isinstance(stmt, ast.If):
                _inspect_expr(
                    stmt.test,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                plat = _platform_comparison(stmt.test)
                body_in = cur.copy()
                orelse_in = cur.copy()
                if plat == "win32":
                    body_in.in_non_win32_path = False
                    orelse_in.in_non_win32_path = True
                elif plat == "non_win32":
                    body_in.in_non_win32_path = True
                    orelse_in.in_non_win32_path = False

                body_out = _walk_block(
                    stmt.body,
                    body_in,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                orelse_out = _walk_block(
                    stmt.orelse,
                    orelse_in,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                body_term = _block_always_terminates(stmt.body)
                orelse_term = bool(stmt.orelse) and _block_always_terminates(stmt.orelse)

                if plat == "win32":
                    if body_term and not orelse_term:
                        # Only non-Windows execution can reach statements after this ``if``.
                        cur = orelse_out
                        cur.in_non_win32_path = True
                    elif not body_term:
                        # Windows execution falls through: post-``if`` code runs on Windows!
                        cur = body_out
                        cur.in_non_win32_path = False
                    else:
                        cur = _merge_branch_envs([body_out, orelse_out])
                elif plat == "non_win32":
                    if orelse_term and not body_term:
                        cur = body_out
                        cur.in_non_win32_path = True
                    elif not orelse_term:
                        cur = orelse_out
                        cur.in_non_win32_path = False
                    else:
                        cur = _merge_branch_envs([body_out, orelse_out])
                else:
                    live_branches: list[_ScopeEnv] = []
                    if not body_term:
                        live_branches.append(body_out)
                    if not orelse_term:
                        live_branches.append(orelse_out)
                    if live_branches:
                        cur = _merge_branch_envs(live_branches)
            elif isinstance(stmt, ast.Try):
                body_out = _walk_block(
                    stmt.body,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                handler_outs: list[_ScopeEnv] = []
                for handler in stmt.handlers:
                    h_in = cur.copy()
                    if handler.name:
                        h_in.silent_vars.discard(handler.name)
                        h_in.flag_bindings[handler.name] = set()
                    h_out = _walk_block(
                        handler.body,
                        h_in,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                    if not _block_always_terminates(handler.body):
                        handler_outs.append(h_out)
                orelse_out = (
                    _walk_block(
                        stmt.orelse,
                        body_out,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                    if stmt.orelse
                    else body_out
                )
                live: list[_ScopeEnv] = []
                if not _block_always_terminates(stmt.body) and not (
                    stmt.orelse and _block_always_terminates(stmt.orelse)
                ):
                    live.append(orelse_out)
                live.extend(handler_outs)
                post_try = _merge_branch_envs(live) if live else cur.copy()
                cur = (
                    _walk_block(
                        stmt.finalbody,
                        post_try,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                    if stmt.finalbody
                    else post_try
                )
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _inspect_expr(
                        item.context_expr,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                    if item.optional_vars is not None:
                        _inspect_expr(
                            item.optional_vars,
                            cur,
                            current_func=current_func,
                            enclosing_non_class_env=enclosing_non_class_env,
                        )
                        for name in _extract_target_names(item.optional_vars):
                            cur.silent_helpers.discard(name)
                            cur.silent_vars.discard(name)
                            cur.flag_bindings[name] = set()
                cur = _walk_block(
                    stmt.body,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _inspect_expr(
                    stmt.iter,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                _inspect_expr(
                    stmt.target,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                loop_in = cur.copy()
                propagated_mods: set[str] = set()
                propagated_calls: set[tuple[str, str]] = set()
                if isinstance(stmt.target, ast.Name):
                    propagated_mods, propagated_calls = _extract_iterable_aliases(
                        stmt.iter, cur
                    )
                for name in _extract_target_names(stmt.target):
                    loop_in.silent_helpers.discard(name)
                    loop_in.silent_vars.discard(name)
                    loop_in.flag_bindings[name] = set()
                    loop_in.module_aliases.pop(name, None)
                    loop_in.direct_call_aliases.pop(name, None)
                if isinstance(stmt.target, ast.Name):
                    if propagated_mods:
                        loop_in.module_aliases[stmt.target.id] = propagated_mods
                    if propagated_calls:
                        loop_in.direct_call_aliases[stmt.target.id] = propagated_calls
                body_out = _walk_block(
                    stmt.body,
                    loop_in,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                loop_in_2 = _merge_branch_envs([loop_in, body_out])
                if (
                    loop_in_2.silent_vars != loop_in.silent_vars
                    or loop_in_2.flag_bindings != loop_in.flag_bindings
                    or loop_in_2.module_aliases != loop_in.module_aliases
                    or loop_in_2.direct_call_aliases != loop_in.direct_call_aliases
                ):
                    body_out = _walk_block(
                        stmt.body,
                        loop_in_2,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                cur = _merge_branch_envs([cur, body_out])
                cur = _walk_block(
                    stmt.orelse,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
            elif isinstance(stmt, ast.While):
                _inspect_expr(
                    stmt.test,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                body_out = _walk_block(
                    stmt.body,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
                loop_in_2 = _merge_branch_envs([cur, body_out])
                if (
                    loop_in_2.silent_vars != cur.silent_vars
                    or loop_in_2.flag_bindings != cur.flag_bindings
                    or loop_in_2.module_aliases != cur.module_aliases
                    or loop_in_2.direct_call_aliases != cur.direct_call_aliases
                ):
                    _inspect_expr(
                        stmt.test,
                        loop_in_2,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                    body_out = _walk_block(
                        stmt.body,
                        loop_in_2,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
                cur = _merge_branch_envs([cur, body_out])
                cur = _walk_block(
                    stmt.orelse,
                    cur,
                    current_func=current_func,
                    enclosing_non_class_env=enclosing_non_class_env,
                )
            elif isinstance(stmt, (ast.Return, ast.Raise, ast.Assert)):
                for child in ast.iter_child_nodes(stmt):
                    _inspect_expr(
                        child,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
            else:
                for child in ast.iter_child_nodes(stmt):
                    _inspect_expr(
                        child,
                        cur,
                        current_func=current_func,
                        enclosing_non_class_env=enclosing_non_class_env,
                    )
        return cur

    root_env = _ScopeEnv(silent_helpers=silent_helpers)
    _walk_block(tree.body, root_env, current_func=None)
    return violations


def _collect_scoped_py_files() -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for target in SCOPE_TARGETS:
        path = REPO_ROOT / target
        assert path.exists(), f"Missing scope target: {target}"
        if path.is_dir():
            for py_file in sorted(path.rglob("*.py")):
                resolved = py_file.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(py_file)
        else:
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(path)
    return files


# ---------------------------------------------------------------------------
# 1. Permanent AST Gate + Self-Test
# ---------------------------------------------------------------------------


def test_ast_gate_scoped_files_have_no_popup_subprocesses() -> None:
    files = _collect_scoped_py_files()
    assert files, "Expected at least one Python file in scope"

    violations: list[str] = []
    for py_file in files:
        rel_path = py_file.relative_to(REPO_ROOT).as_posix()
        source = py_file.read_text(encoding="utf-8")
        violations.extend(scan_source_for_subprocess_violations(source, rel_path=rel_path))

    assert not violations, "Windows no-popup subprocess AST gate violations:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "label,rel_path,snippet,expected_substr",
    [
        (
            "bare_subprocess_run",
            "bare_subprocess_run.py",
            'import subprocess\nsubprocess.run(["echo", "hi"])\n',
            "subprocess.run",
        ),
        (
            "aliased_subprocess_run",
            "aliased_subprocess_run.py",
            'import subprocess as sp\nsp.run(["echo", "hi"])\n',
            "subprocess.run",
        ),
        (
            "from_subprocess_popen",
            "from_subprocess_popen.py",
            'from subprocess import Popen\nPopen(["echo", "hi"])\n',
            "subprocess.Popen",
        ),
        (
            "os_system",
            "os_system.py",
            'import os\nos.system("echo hi")\n',
            "os.system",
        ),
        (
            "os_popen_alias",
            "os_popen_alias.py",
            'import os as _os\n_os.popen("echo hi")\n',
            "os.popen",
        ),
        (
            "bitor_pair",
            "bitor_pair.py",
            "flags = DETACHED_PROCESS | CREATE_NO_WINDOW\n",
            "DETACHED_PROCESS and CREATE_NO_WINDOW",
        ),
        (
            "bitor_chain",
            "bitor_chain.py",
            "flags = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW\n",
            "DETACHED_PROCESS and CREATE_NO_WINDOW",
        ),
        (
            "bitor_via_assigned_flag_detached",
            "bitor_via_assigned_flag_detached.py",
            "import subprocess\n"
            "flags = subprocess.CREATE_NO_WINDOW\n"
            "subprocess.Popen(['echo', 'hi'], creationflags=flags | subprocess.DETACHED_PROCESS)\n",
            "DETACHED_PROCESS and CREATE_NO_WINDOW",
        ),
        (
            "bitor_via_assigned_flag_new_console",
            "bitor_via_assigned_flag_new_console.py",
            "import subprocess\n"
            "flags = subprocess.CREATE_NO_WINDOW\n"
            "subprocess.Popen(['echo', 'hi'], creationflags=flags | subprocess.CREATE_NEW_CONSOLE)\n",
            "CREATE_NEW_CONSOLE and CREATE_NO_WINDOW",
        ),
        (
            "sibling_function_kw_scope_leak",
            "sibling_function_kw_scope_leak.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def safe_sibling(cmd):\n"
            "    kw = windows_silent_subprocess_kwargs()\n"
            "    return subprocess.Popen(cmd, **kw)\n"
            "def unsafe_sibling(cmd):\n"
            "    kw = {}\n"
            "    return subprocess.Popen(cmd, **kw)\n",
            "subprocess.Popen",
        ),
        (
            "reassigned_kw_clears_protection",
            "reassigned_kw_clears_protection.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    kw = windows_silent_subprocess_kwargs()\n"
            "    kw = {}\n"
            "    return subprocess.Popen(cmd, **kw)\n",
            "subprocess.Popen",
        ),
        (
            "use_before_assign_kw",
            "use_before_assign_kw.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd, kw):\n"
            "    proc = subprocess.Popen(cmd, **kw)\n"
            "    kw = windows_silent_subprocess_kwargs()\n"
            "    return proc\n",
            "subprocess.Popen",
        ),
        (
            "non_terminating_win32_branch_fallthrough",
            "fractalpus/autopilot/daemon_supervisor.py",
            "import subprocess\n"
            "def _spawn_background_daemon(cmd, target_platform):\n"
            "    if target_platform == 'win32':\n"
            "        note = 'forgot to return'\n"
            "    return subprocess.Popen(cmd, start_new_session=True, creationflags=0)\n",
            "subprocess.Popen",
        ),
        (
            "sibling_local_helper_alias_leak",
            "sibling_local_helper_alias_leak.py",
            "import subprocess\n"
            "def safe_sibling(cmd):\n"
            "    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs as opts\n"
            "    return subprocess.Popen(cmd, **opts())\n"
            "def unsafe_sibling(cmd, opts=dict):\n"
            "    return subprocess.Popen(cmd, **opts())\n",
            "subprocess.Popen",
        ),
        (
            "subscript_augassign_conflicting_flag",
            "subscript_augassign_conflicting_flag.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    kw = windows_silent_subprocess_kwargs()\n"
            "    kw['creationflags'] |= subprocess.CREATE_NEW_CONSOLE\n"
            "    return subprocess.Popen(cmd, **kw)\n",
            "CREATE_NEW_CONSOLE and CREATE_NO_WINDOW",
        ),
        (
            "dict_literal_override_defeats_suppression",
            "dict_literal_override_defeats_suppression.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    return subprocess.Popen(cmd, **{**windows_silent_subprocess_kwargs(), 'creationflags': 0})\n",
            "subprocess.Popen",
        ),
        (
            "loop_reassignment_clears_kw",
            "loop_reassignment_clears_kw.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    kw = windows_silent_subprocess_kwargs()\n"
            "    for _ in range(2):\n"
            "        kw = {}\n"
            "    return subprocess.Popen(cmd, **kw)\n",
            "subprocess.Popen",
        ),
        (
            "loop_carried_reassignment_clears_kw",
            "loop_carried_reassignment_clears_kw.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    kw = windows_silent_subprocess_kwargs()\n"
            "    for _ in range(2):\n"
            "        subprocess.Popen(cmd, **kw)\n"
            "        kw = {}\n",
            "subprocess.Popen",
        ),
        (
            "with_suppress_win32_fallthrough",
            "fractalpus/autopilot/daemon_supervisor.py",
            "import contextlib, subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def _spawn_background_daemon(cmd, target_platform):\n"
            "    if target_platform == 'win32':\n"
            "        with contextlib.suppress(OSError):\n"
            "            return subprocess.Popen(cmd, **windows_silent_subprocess_kwargs())\n"
            "    return subprocess.Popen(cmd, start_new_session=True, creationflags=0)\n",
            "subprocess.Popen",
        ),
        (
            "assignment_target_subprocess_call",
            "assignment_target_subprocess_call.py",
            "import subprocess\n"
            "def f(slots, cmd):\n"
            "    slots[subprocess.run(cmd).returncode] = 1\n",
            "subprocess.run",
        ),
        (
            "class_body_kw_does_not_shield_method",
            "class_body_kw_does_not_shield_method.py",
            "from subprocess import run\n"
            "kw = {}\n"
            "class C:\n"
            "    kw = {'creationflags': 0x08000000}\n"
            "    def f(self):\n"
            "        return run(['cmd'], **kw)\n",
            "subprocess.run",
        ),
        (
            "comprehension_target_shadows_silent_kw",
            "comprehension_target_shadows_silent_kw.py",
            "from subprocess import run\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "kw = windows_silent_subprocess_kwargs()\n"
            "procs = [run(['cmd'], **kw) for kw in [{}]]\n",
            "subprocess.run",
        ),
        (
            "else_branch_subprocess_alias",
            "else_branch_subprocess_alias.py",
            "debug = False\n"
            "if debug:\n"
            "    pass\n"
            "else:\n"
            "    from subprocess import run as launch\n"
            "launch(['cmd'])\n",
            "subprocess.run",
        ),
        (
            "misleading_zero_create_no_window_binding",
            "misleading_zero_create_no_window_binding.py",
            "from subprocess import run\n"
            "CREATE_NO_WINDOW = 0\n"
            "run(['cmd'], creationflags=CREATE_NO_WINDOW)\n",
            "subprocess.run",
        ),
        (
            "class_comprehension_does_not_inherit_class_kw",
            "class_comprehension_does_not_inherit_class_kw.py",
            "from subprocess import run\n"
            "kw = {}\n"
            "class C:\n"
            "    kw = {'creationflags': 0x08000000}\n"
            "    procs = [run(['cmd'], **kw) for _ in range(1)]\n",
            "subprocess.run",
        ),
        (
            "nested_class_does_not_inherit_outer_class_kw",
            "nested_class_does_not_inherit_outer_class_kw.py",
            "from subprocess import run\n"
            "kw = {}\n"
            "class Outer:\n"
            "    kw = {'creationflags': 0x08000000}\n"
            "    class Inner:\n"
            "        proc = run(['cmd'], **kw)\n",
            "subprocess.run",
        ),
        (
            "conflicting_branch_module_aliases",
            "conflicting_branch_module_aliases.py",
            "flag = False\n"
            "if flag:\n"
            "    import os as runner\n"
            "else:\n"
            "    import subprocess as runner\n"
            "runner.run(['cmd'])\n",
            "subprocess.run",
        ),
        (
            "computed_conflicting_flag_shift",
            "computed_conflicting_flag_shift.py",
            "import subprocess\n"
            "CREATE_NEW_CONSOLE = 1 << 4\n"
            "subprocess.Popen(['cmd'], creationflags=CREATE_NEW_CONSOLE | subprocess.CREATE_NO_WINDOW)\n",
            "CREATE_NEW_CONSOLE and CREATE_NO_WINDOW",
        ),
        (
            "comprehension_callable_rebinding",
            "comprehension_callable_rebinding.py",
            "from subprocess import run\n"
            "procs = [run(['cmd']) for run in [run]]\n",
            "subprocess.run",
        ),
    ],
)
def test_ast_gate_self_test_catches_bad_snippets(
    label: str,
    rel_path: str,
    snippet: str,
    expected_substr: str,
) -> None:
    violations = scan_source_for_subprocess_violations(snippet, rel_path=rel_path)
    assert violations, f"AST gate failed to catch synthetic bad snippet: {label}"
    assert any(expected_substr in v for v in violations), violations


@pytest.mark.parametrize(
    "label,rel_path,snippet",
    [
        (
            "unpack_helper",
            "unpack_helper.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "subprocess.run(['echo', 'hi'], **windows_silent_subprocess_kwargs())\n",
        ),
        (
            "dict_update_helper",
            "dict_update_helper.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    kw = {'capture_output': True}\n"
            "    kw.update(windows_silent_subprocess_kwargs())\n"
            "    return subprocess.run(cmd, **kw)\n",
        ),
        (
            "explicit_create_no_window",
            "explicit_create_no_window.py",
            "import subprocess\n"
            "subprocess.run(['echo', 'hi'], creationflags=subprocess.CREATE_NO_WINDOW)\n",
        ),
        (
            "merged_dict_unpack",
            "merged_dict_unpack.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd, run_kwargs):\n"
            "    return subprocess.run(cmd, **{**run_kwargs, **windows_silent_subprocess_kwargs()})\n",
        ),
        (
            "terminating_win32_branch_daemon_supervisor",
            "fractalpus/autopilot/daemon_supervisor.py",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def _spawn_background_daemon(cmd, target_platform):\n"
            "    if target_platform == 'win32':\n"
            "        return subprocess.Popen(cmd, **windows_silent_subprocess_kwargs())\n"
            "    return subprocess.Popen(cmd, start_new_session=True, creationflags=0)\n",
        ),
    ],
)
def test_ast_gate_self_test_accepts_valid_snippets(
    label: str, rel_path: str, snippet: str
) -> None:
    violations = scan_source_for_subprocess_violations(snippet, rel_path=rel_path)
    assert not violations, f"AST gate rejected valid snippet {label}: {violations}"


# ---------------------------------------------------------------------------
# 2. Helper Contract Tests (fractalpus/subprocess_utils.py & fallbacks)
# ---------------------------------------------------------------------------


def test_subprocess_utils_is_pure_stdlib() -> None:
    utils_path = REPO_ROOT / "fractalpus" / "subprocess_utils.py"
    assert utils_path.is_file(), "Missing fractalpus/subprocess_utils.py"
    tree = ast.parse(utils_path.read_text(encoding="utf-8"), filename=str(utils_path))

    non_stdlib: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in sys.stdlib_module_names and top != "__future__":
                    non_stdlib.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                non_stdlib.append(f"line {node.lineno}: relative import {node.module}")
                continue
            top = (node.module or "").split(".")[0]
            if top not in sys.stdlib_module_names and top != "__future__":
                non_stdlib.append(f"line {node.lineno}: from {node.module} import ...")

    assert not non_stdlib, "fractalpus/subprocess_utils.py must be pure stdlib:\n" + "\n".join(non_stdlib)


def test_windows_silent_subprocess_kwargs_win32_contract() -> None:
    from fractalpus.subprocess_utils import (
        WIN32_CREATE_NEW_CONSOLE as HELPER_NEW_CONSOLE,
        WIN32_CREATE_NO_WINDOW as HELPER_NO_WINDOW,
        WIN32_DETACHED_PROCESS as HELPER_DETACHED,
        windows_silent_subprocess_kwargs,
    )

    assert HELPER_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert HELPER_DETACHED == WIN32_DETACHED_PROCESS
    assert HELPER_NEW_CONSOLE == WIN32_CREATE_NEW_CONSOLE

    kw_default = windows_silent_subprocess_kwargs(platform="win32")
    assert kw_default["creationflags"] == WIN32_CREATE_NO_WINDOW

    raw_flags = (
        WIN32_DETACHED_PROCESS
        | WIN32_CREATE_NEW_CONSOLE
        | WIN32_CREATE_NEW_PROCESS_GROUP
        | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    kw_stripped = windows_silent_subprocess_kwargs(creationflags=raw_flags, platform="win32")
    flags = kw_stripped["creationflags"]
    assert (flags & WIN32_DETACHED_PROCESS) == 0
    assert (flags & WIN32_CREATE_NEW_CONSOLE) == 0
    assert (flags & WIN32_CREATE_NO_WINDOW) != 0
    assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0
    assert (flags & WIN32_CREATE_BREAKAWAY_FROM_JOB) != 0

    if hasattr(subprocess, "STARTUPINFO"):
        si = kw_stripped.get("startupinfo")
        assert si is not None
        assert bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        assert si.wShowWindow == subprocess.SW_HIDE


def test_windows_silent_subprocess_kwargs_non_win32_contract() -> None:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    assert windows_silent_subprocess_kwargs(0, platform="linux") == {}
    assert windows_silent_subprocess_kwargs(4, platform="linux") == {"creationflags": 4}


def _load_module_from_path(rel_path: str, module_name: str) -> Any:
    script_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_invoke_astra_portable(
    module_name: str = "_invoke_astra_portable_test",
) -> Any:
    return _load_module_from_path("scripts/invoke_astra_portable.py", module_name)


def test_invoke_astra_portable_standalone_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Block fractalpus.subprocess_utils to force the standalone fallback path.
    monkeypatch.setitem(sys.modules, "fractalpus.subprocess_utils", None)
    mod_name = "_invoke_astra_portable_standalone_test"
    try:
        mod = _load_invoke_astra_portable(module_name=mod_name)
        helper = getattr(mod, "windows_silent_subprocess_kwargs", None)
        assert callable(helper), (
            "scripts/invoke_astra_portable.py must define standalone fallback "
            "windows_silent_subprocess_kwargs"
        )

        raw = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE | WIN32_CREATE_NEW_PROCESS_GROUP
        kw_win = helper(creationflags=raw, platform="win32")
        flags = kw_win["creationflags"]
        assert (flags & WIN32_DETACHED_PROCESS) == 0
        assert (flags & WIN32_CREATE_NEW_CONSOLE) == 0
        assert (flags & WIN32_CREATE_NO_WINDOW) != 0
        assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0
        if hasattr(subprocess, "STARTUPINFO"):
            si = kw_win.get("startupinfo")
            assert si is not None
            assert bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
            assert si.wShowWindow == subprocess.SW_HIDE

        assert helper(0, platform="linux") == {}
        assert helper(4, platform="linux") == {"creationflags": 4}
    finally:
        sys.modules.pop(mod_name, None)


@pytest.mark.parametrize(
    "rel_script",
    [
        "fractalpus/hook_isolation_canary.py",
        "fractalpus/doctor.py",
        "fractalpus/worktree_ops.py",
        "fractalpus/smartscripts/ops_autopilot.py",
    ],
)
def test_standalone_entrypoints_isolated_help_and_fallback(
    rel_script: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify both import-error fallback and direct -I -S -B / -B -E -S execution.
    mod_name = f"_standalone_entry_{Path(rel_script).stem}_test"
    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "fractalpus.subprocess_utils", None)
        try:
            mod = _load_module_from_path(rel_script, mod_name)
            raw = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE | WIN32_CREATE_NEW_PROCESS_GROUP
            kw_win = mod.windows_silent_subprocess_kwargs(creationflags=raw, platform="win32")
            flags = kw_win["creationflags"]
            assert (flags & WIN32_DETACHED_PROCESS) == 0
            assert (flags & WIN32_CREATE_NEW_CONSOLE) == 0
            assert (flags & WIN32_CREATE_NO_WINDOW) != 0
            assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0
            assert mod.windows_silent_subprocess_kwargs(0, platform="linux") == {}
        finally:
            sys.modules.pop(mod_name, None)

    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    script_path = str(REPO_ROOT / rel_script)
    for flags_argv in (["-I", "-S", "-B"], ["-B", "-E", "-S"]):
        proc = subprocess.run(
            [sys.executable, *flags_argv, script_path, "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        assert proc.returncode == 0, (
            f"Standalone {rel_script} failed with {flags_argv}: {proc.stderr}"
        )


# ---------------------------------------------------------------------------
# 3. Behavioral Smoke Tests & Real Windows Child Console Probe
# ---------------------------------------------------------------------------


def _assert_no_popup_win32(kwargs: dict[str, Any], *, require_group: bool = False) -> None:
    flags = int(kwargs.get("creationflags", 0))
    assert (flags & WIN32_CREATE_NO_WINDOW) != 0, f"Missing CREATE_NO_WINDOW in {kwargs!r}"
    assert (flags & WIN32_DETACHED_PROCESS) == 0, f"DETACHED_PROCESS must be stripped in {kwargs!r}"
    assert (flags & WIN32_CREATE_NEW_CONSOLE) == 0, (
        f"CREATE_NEW_CONSOLE must be stripped in {kwargs!r}"
    )
    if require_group:
        assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0, (
            f"Missing CREATE_NEW_PROCESS_GROUP in {kwargs!r}"
        )


def test_behavioral_hook_isolation_canary_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus import hook_isolation_canary

    monkeypatch.setattr(sys, "platform", "win32")
    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"decision": "allow"}).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = hook_isolation_canary._probe(
        "benign_command",
        "allow",
        [sys.executable, "hook.py"],
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}}},
        str(tmp_path),
        {},
    )
    assert res["ok"] is True
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_daemon_supervisor_win32_primary_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.autopilot import daemon_supervisor

    class _FakeProc:
        pid = 12345

        def poll(self) -> None:
            return None

    calls: list[dict[str, Any]] = []

    def fake_popen_primary(*args: Any, **kwargs: Any) -> _FakeProc:
        calls.append(dict(kwargs))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen_primary)
    _, receipt_primary = daemon_supervisor._spawn_background_daemon(
        ["python", "daemon.py"],
        cwd=tmp_path,
        stderr_fh=None,
        platform="win32",
    )
    assert len(calls) == 1
    primary_flags = calls[0]["creationflags"]
    assert primary_flags == (
        WIN32_CREATE_NO_WINDOW | WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    assert (primary_flags & WIN32_DETACHED_PROCESS) == 0
    assert (primary_flags & WIN32_CREATE_NEW_CONSOLE) == 0
    assert receipt_primary["creationflags"] == primary_flags

    calls.clear()

    def fake_popen_fallback(*args: Any, **kwargs: Any) -> _FakeProc:
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied")
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen_fallback)
    _, receipt_fallback = daemon_supervisor._spawn_background_daemon(
        ["python", "daemon.py"],
        cwd=tmp_path,
        stderr_fh=None,
        platform="win32",
    )
    assert len(calls) == 2
    fallback_flags = calls[1]["creationflags"]
    assert fallback_flags == (WIN32_CREATE_NO_WINDOW | WIN32_CREATE_NEW_PROCESS_GROUP)
    assert (fallback_flags & WIN32_DETACHED_PROCESS) == 0
    assert (fallback_flags & WIN32_CREATE_NEW_CONSOLE) == 0
    assert receipt_fallback["breakaway_fallback_used"] is True
    assert receipt_fallback["creationflags"] == fallback_flags


def test_behavioral_phase4_shared_run_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.autopilot.phase4_cells import _shared

    monkeypatch.setattr(sys, "platform", "win32")
    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc, out, err = _shared._run_cmd(["git", "status"], tmp_path)
    assert (rc, out, err) == (0, "ok", "")
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_worktree_pool_run_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.bus import worktree_pool

    monkeypatch.setattr(sys, "platform", "win32")
    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="clean", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc, out, err = worktree_pool._run_command(["git", "status"])
    assert (rc, out, err) == (0, "clean", "")
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_federation_send_via_mcp_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.comms import federation

    monkeypatch.setattr(sys, "platform", "win32")
    captured: list[dict[str, Any]] = []

    class _FakePipePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.append(dict(kwargs))
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8")
                + b"\n"
                + json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
                }).encode("utf-8")
                + b"\n"
            )
            self.stderr = io.BytesIO(b"")

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    monkeypatch.setattr(subprocess, "Popen", _FakePipePopen)
    res = federation.send_via_mcp_stdio(
        ["python", "-m", "fake_mcp"],
        tool_name="ping",
        arguments={"hello": "world"},
    )
    assert res["ok"] is True
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_invoke_astra_portable_git_and_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_name = "_invoke_astra_portable_behavioral_test"
    try:
        mod = _load_invoke_astra_portable(module_name=mod_name)

        # Verify POSIX safety: even without subprocess.CREATE_NEW_PROCESS_GROUP, win32 kwargs build
        # cleanly without AttributeError, and linux returns start_new_session=True (no creationflags).
        with monkeypatch.context() as posix_mp:
            posix_mp.delattr(subprocess, "CREATE_NEW_PROCESS_GROUP", raising=False)
            win_kw = mod._silent_codex_popen_kwargs(platform="win32")
            _assert_no_popup_win32(win_kw, require_group=True)
            linux_kw = mod._silent_codex_popen_kwargs(platform="linux")
            assert linux_kw == {"start_new_session": True}

        # Exercise public Win32 code paths by setting sys.platform (leaving os.name untouched so
        # pathlib.Path and pytest internals stay POSIX-safe on Linux CI).
        monkeypatch.setattr(sys, "platform", "win32")

        (tmp_path / ".git").mkdir()
        fake_codex = tmp_path / "codex.exe"
        fake_codex.write_bytes(b"")

        run_captured: list[dict[str, Any]] = []

        def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            run_captured.append(dict(kwargs))
            return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        mod._collect_git_diff(tmp_path)
        assert run_captured, "Expected _collect_git_diff to invoke subprocess.run"
        for kw in run_captured:
            _assert_no_popup_win32(kw)

        popen_captured: list[dict[str, Any]] = []

        class _FakeCodexPopen:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                popen_captured.append(dict(kwargs))
                self.pid = 23456
                self.returncode = 0

            def poll(self) -> int:
                return 0

            def communicate(
                self, input: bytes | None = None, timeout: float | None = None
            ) -> tuple[bytes, bytes]:
                return b"ok\n", b""

        monkeypatch.setattr(subprocess, "Popen", _FakeCodexPopen)
        rc = mod.main([
            "--codex-exe",
            str(fake_codex),
            "--cwd",
            str(tmp_path),
            "--policy-root",
            str(REPO_ROOT),
            "--prompt",
            "Inspect README.md",
            "--no-worktree",
        ])
        assert rc == 0
        assert len(popen_captured) == 1
        _assert_no_popup_win32(popen_captured[0], require_group=True)
    finally:
        sys.modules.pop(mod_name, None)


def test_behavioral_native_cutover_dispatcher_hook_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher

    monkeypatch.setattr(sys, "platform", "win32")

    shim_dir = tmp_path / "hooks"
    shim_dir.mkdir(parents=True)
    (shim_dir / "native_hook_shim.py").write_text("# shim\n", encoding="utf-8")
    fake_exe = tmp_path / "native.exe"
    fake_exe.write_bytes(b"")

    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"decision": "allow"}).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    dispatcher = NativeHotPathDispatcher(repo_root=tmp_path)
    dispatcher._run_hook_canary(fake_exe, "0" * 64, timeout_s=5.0)

    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 real child console probe")
@pytest.mark.parametrize(
    "raw_flags",
    [
        0,
        WIN32_CREATE_NEW_PROCESS_GROUP,
        WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP,
        WIN32_CREATE_NEW_CONSOLE | WIN32_CREATE_NEW_PROCESS_GROUP,
    ],
)
def test_win32_real_child_has_no_console_window(raw_flags: int) -> None:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    probe_code = "import ctypes; print(int(ctypes.windll.kernel32.GetConsoleWindow()))"
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        **windows_silent_subprocess_kwargs(creationflags=raw_flags),
    )
    assert proc.returncode == 0, f"Child probe failed: {proc.stderr}"
    assert proc.stdout.strip() == "0", (
        f"Expected GetConsoleWindow() == 0 for raw_flags={raw_flags:#x}, got {proc.stdout!r}"
    )
