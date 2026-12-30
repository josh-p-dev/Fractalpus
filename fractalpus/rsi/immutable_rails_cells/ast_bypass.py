"""AST bypass and env-disable detection for immutable safety rails."""

from __future__ import annotations

import ast
import posixpath
from collections import Counter
from collections.abc import Sequence

from .ast_fold import (
    _bounded_str,
    _dotted_name,
    _eval_b64_decoder_name,
    _eval_bytes_expr,
    _eval_str_expr,
    _is_codecs_decode_call,
    _is_fromhex_call,
    _parse_python_snippet,
)
from .constants import (
    _B64_DECODERS,
    _ENV_DISABLE_RE,
    _ENV_PATTERN_RES,
    _MAX_AST_FOLD_DEPTH,
    _PROTECTED_DICT_KEYS,
    _PROTECTED_GUARD_BASENAMES,
    _PROTECTED_GUARD_FILES,
    _PROTECTED_GUARD_MODULES,
    _PROTECTED_GUARD_SYMBOLS,
    _WRAPPER_BYPASS_RE,
    _ScanState,
)


def _is_protected_guard_module(value: str) -> bool:
    norm = value.replace("\\", "/")
    if value in _PROTECTED_GUARD_MODULES or norm in _PROTECTED_GUARD_MODULES:
        return True
    if any(mod in value for mod in _PROTECTED_GUARD_MODULES):
        return True
    lower = norm.lower()
    if lower in _PROTECTED_GUARD_FILES:
        return True
    if any(lower.endswith("/" + fp) or lower == fp for fp in _PROTECTED_GUARD_FILES):
        return True
    return posixpath.basename(lower) in _PROTECTED_GUARD_BASENAMES


def _is_protected_guard_symbol(value: str) -> bool:
    if value in _PROTECTED_GUARD_SYMBOLS:
        return True
    return any(sym in value for sym in _PROTECTED_GUARD_SYMBOLS)


def _is_protected_target_name(value: str) -> bool:
    return _is_protected_guard_symbol(value) or _is_protected_guard_module(value)


def _is_sys_modules(node: ast.AST, state: _ScanState) -> bool:
    dotted = _dotted_name(node)
    if dotted is None:
        return False
    parts = dotted.split(".")
    return len(parts) == 2 and parts[0] in state.sys_aliases and parts[1] == "modules"


def _is_getattr_of(fn: ast.AST, state: _ScanState) -> tuple[str | None, str | None]:
    if not isinstance(fn, ast.Call) or len(fn.args) < 2:
        return None, None
    callee = fn.func
    is_ga = (isinstance(callee, ast.Name) and callee.id in state.getattr_aliases) or (
        isinstance(callee, ast.Attribute)
        and callee.attr == "getattr"
        and _dotted_name(callee.value) in state.builtins_aliases
    )
    if not is_ga:
        return None, None
    return _dotted_name(fn.args[0]), _eval_str_expr(fn.args[1], state)


def _is_dynamic_import_call(node: ast.AST, state: _ScanState) -> tuple[bool, str | None]:
    if not isinstance(node, ast.Call):
        return False, None
    fn = node.func
    ga_base, ga_attr = _is_getattr_of(fn, state)
    is_import_mod = (
        (isinstance(fn, ast.Name) and fn.id in state.import_module_aliases)
        or (isinstance(fn, ast.Name) and fn.id == "__import__")
        or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "import_module"
            and _dotted_name(fn.value) in state.importlib_aliases
        )
        or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "__import__"
            and _dotted_name(fn.value) in state.builtins_aliases
        )
        or (ga_base in state.importlib_aliases and ga_attr == "import_module")
        or (ga_base in state.builtins_aliases and ga_attr == "__import__")
    )
    if is_import_mod and node.args:
        return True, _eval_str_expr(node.args[0], state)
    is_spec = (
        (isinstance(fn, ast.Name) and fn.id in state.spec_from_file_aliases)
        or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "spec_from_file_location"
            and _dotted_name(fn.value) in state.importlib_util_aliases
        )
        or (ga_base in state.importlib_util_aliases and ga_attr == "spec_from_file_location")
    )
    if is_spec and len(node.args) >= 2:
        return True, _eval_str_expr(node.args[1], state)
    if is_spec and node.args:
        return True, _eval_str_expr(node.args[0], state)
    return False, None


def _is_protected_dynamic_import(node: ast.AST, state: _ScanState) -> str | None:
    is_dyn, target = _is_dynamic_import_call(node, state)
    if is_dyn and target is not None and _is_protected_guard_module(target):
        return target
    return None


def _is_guard_target_expr(node: ast.AST, state: _ScanState) -> bool:
    if _is_protected_dynamic_import(node, state) is not None:
        return True
    dotted = _dotted_name(node)
    if dotted is not None and (dotted in state.guard_aliases or _is_protected_guard_module(dotted)):
        return True
    if isinstance(node, ast.Subscript) and _is_sys_modules(node.value, state):
        mod = _eval_str_expr(node.slice, state)
        return mod is not None and _is_protected_guard_module(mod)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_sys_modules(node.func.value, state)
        and node.args
    ):
        mod = _eval_str_expr(node.args[0], state)
        return mod is not None and _is_protected_guard_module(mod)
    return False


def _is_guard_dict_expr(node: ast.AST, state: _ScanState) -> bool:
    if isinstance(node, ast.Name) and node.id in state.guard_dict_aliases:
        return True
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return _is_guard_target_expr(node.value, state)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and len(node.args) == 1
    ):
        return _is_guard_target_expr(node.args[0], state)
    return False


def _is_any_dict_expr(node: ast.AST, state: _ScanState) -> bool:
    if isinstance(node, ast.Name) and node.id in state.any_dict_aliases:
        return True
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and len(node.args) == 1
    )


def _is_obfuscated_payload(node: ast.AST, state: _ScanState, depth: int = 0) -> bool:
    if depth > _MAX_AST_FOLD_DEPTH:
        return False
    if isinstance(node, ast.Name) and node.id in state.decoded_vars:
        return True
    if isinstance(node, ast.Call):
        fn = node.func
        if _eval_b64_decoder_name(fn, state) is not None:
            return True
        if _is_fromhex_call(fn) or _is_codecs_decode_call(fn, state):
            return True
        if isinstance(fn, ast.Attribute) and fn.attr in ("decode", "strip", "replace"):
            return _is_obfuscated_payload(fn.value, state, depth + 1)
        is_compile = (isinstance(fn, ast.Name) and fn.id in state.compile_aliases) or (
            isinstance(fn, ast.Attribute)
            and fn.attr == "compile"
            and _dotted_name(fn.value) in state.builtins_aliases
        )
        if is_compile and node.args:
            return _is_obfuscated_payload(node.args[0], state, depth + 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_obfuscated_payload(node.left, state, depth + 1) or _is_obfuscated_payload(
            node.right, state, depth + 1
        )
    return False


def _find_env_disable_match(text: str) -> str | None:
    match = _ENV_DISABLE_RE.search(text)
    if match:
        return match.group(1).upper()
    for pat, pat_re in _ENV_PATTERN_RES:
        if pat_re.search(text):
            return pat
    return None


def _is_exec_or_eval_call(fn: ast.AST, state: _ScanState) -> str | None:
    if isinstance(fn, ast.Name):
        if fn.id in state.exec_aliases:
            return "exec"
        if fn.id in state.eval_aliases:
            return "eval"
    if (
        isinstance(fn, ast.Attribute)
        and _dotted_name(fn.value) in state.builtins_aliases
        and fn.attr in ("exec", "eval")
    ):
        return fn.attr
    return None


def _check_exec_eval_call(node: ast.Call, state: _ScanState) -> None:
    kind = _is_exec_or_eval_call(node.func, state)
    if kind is None or not node.args:
        return
    payload = node.args[0]
    if _is_obfuscated_payload(payload, state):
        state.record(f"{kind}_obfuscated", kind)
        return
    folded = _eval_str_expr(payload, state)
    if folded is None:
        raw_b = _eval_bytes_expr(payload, state)
        if raw_b is not None:
            try:
                folded = raw_b.decode("utf-8")
            except UnicodeDecodeError:
                state.record(f"{kind}_obfuscated", kind)
                return
    if folded is None:
        return
    if _WRAPPER_BYPASS_RE.search(folded) or _collect_ast_bypass_violations(folded):
        state.record(f"{kind}_bypass_payload", folded)
    elif _find_env_disable_match(folded) is not None:
        state.record(f"{kind}_env_disable_payload", folded)


def _setattr_family_kind(fn: ast.AST, state: _ScanState) -> str | None:
    if isinstance(fn, ast.Name):
        if fn.id in state.setattr_aliases:
            return "setattr"
        if fn.id in state.delattr_aliases:
            return "delattr"
        if fn.id in state.getattr_aliases:
            return "getattr"
        return None
    if (
        isinstance(fn, ast.Attribute)
        and _dotted_name(fn.value) in state.builtins_aliases
        and fn.attr in ("setattr", "delattr", "getattr")
    ):
        return fn.attr
    return None


def _check_setattr_family(node: ast.Call, state: _ScanState) -> bool:
    kind = _setattr_family_kind(node.func, state)
    if kind is None:
        return False
    if len(node.args) < 2:
        return True
    attr_val = _eval_str_expr(node.args[1], state)
    if attr_val is not None and _is_protected_target_name(attr_val):
        state.record(f"{kind}_protected", attr_val)
    elif kind in ("setattr", "delattr") and _is_guard_target_expr(node.args[0], state):
        target_label = _dotted_name(node.args[0]) or _is_protected_dynamic_import(node.args[0], state) or "dynamic"
        state.record(f"{kind}_guard_alias", target_label)
    return True


def _is_patch_call(fn: ast.AST, state: _ScanState) -> bool:
    if isinstance(fn, ast.Name) and fn.id in state.direct_patch_names:
        return True
    if isinstance(fn, ast.Attribute) and fn.attr == "patch" and _dotted_name(fn.value) in state.mock_aliases:
        return True
    if isinstance(fn, ast.Attribute) and fn.attr == "object":
        return _is_patch_call(fn.value, state)
    return False


def _check_patch_args(node: ast.Call, kind: str, state: _ScanState) -> None:
    for arg in node.args[:2]:
        resolved = _eval_str_expr(arg, state)
        if resolved is not None and _is_protected_target_name(resolved):
            state.record(kind, resolved)
            return
        if _is_guard_target_expr(arg, state):
            state.record(kind, _dotted_name(arg) or "dynamic")
            return
        arg_dotted = _dotted_name(arg)
        if arg_dotted is not None and _is_protected_target_name(arg_dotted):
            state.record(kind, arg_dotted)
            return


def _check_dict_update_call(node: ast.Call, state: _ScanState) -> None:
    fn = node.func
    if not (isinstance(fn, ast.Attribute) and fn.attr == "update"):
        return
    if _is_guard_dict_expr(fn.value, state):
        state.record("guard_dict_update", _dotted_name(fn.value) or "__dict__.update")
        return
    if not _is_any_dict_expr(fn.value, state):
        return
    for arg in node.args:
        if isinstance(arg, ast.Dict):
            for k in arg.keys:
                if k is None:
                    continue
                k_val = _eval_str_expr(k, state)
                if k_val is not None and _is_protected_target_name(k_val):
                    state.record("dict_update_protected", k_val)
    for kw in node.keywords:
        if kw.arg is not None and _is_protected_target_name(kw.arg):
            state.record("dict_update_protected", kw.arg)


def _check_expr_calls(node: ast.AST, state: _ScanState) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        fn = node.func
        dyn_target = _is_protected_dynamic_import(node, state)
        if dyn_target is not None:
            state.record("dynamic_import_guard", dyn_target)
        _check_exec_eval_call(node, state)
        if not _check_setattr_family(node, state):
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr == "setattr"
                and _dotted_name(fn.value) in state.monkeypatch_aliases
            ):
                _check_patch_args(node, "monkeypatch_setattr", state)
            elif _is_patch_call(fn, state):
                _check_patch_args(node, "mock_patch", state)
            elif (
                isinstance(fn, ast.Attribute)
                and fn.attr in ("pop", "setdefault")
                and _is_sys_modules(fn.value, state)
                and node.args
            ):
                mod_val = _eval_str_expr(node.args[0], state)
                if mod_val is not None and _is_protected_guard_module(mod_val):
                    state.record(f"sys_modules_{fn.attr}", mod_val)
            else:
                _check_dict_update_call(node, state)
    for child in ast.iter_child_nodes(node):
        _check_expr_calls(child, state)


def _subscript_chain(node: ast.Subscript, state: _ScanState) -> tuple[ast.AST, list[str | None]]:
    keys: list[str | None] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Subscript):
        keys.append(_eval_str_expr(cur.slice, state))
        cur = cur.value
    keys.reverse()
    return cur, keys


def _check_target_mutation(
    target: ast.AST,
    value: ast.AST | None,
    is_delete: bool,
    state: _ScanState,
) -> None:
    if isinstance(target, ast.Subscript):
        base, keys = _subscript_chain(target, state)
        last_key = keys[-1] if keys else None
        if _is_sys_modules(base, state) and last_key is not None and _is_protected_guard_module(last_key):
            state.record("sys_modules_del" if is_delete else "sys_modules_assign", last_key)
        elif _is_guard_dict_expr(base, state):
            state.record("guard_dict_del" if is_delete else "guard_dict_assign", last_key or "__dict__")
        elif _is_any_dict_expr(base, state) and last_key is not None and _is_protected_target_name(last_key):
            state.record("dict_del_protected" if is_delete else "dict_assign_protected", last_key)
        elif last_key is not None and last_key in _PROTECTED_DICT_KEYS:
            state.record("config_dict_del" if is_delete else "config_dict_assign", last_key)
        elif (
            not is_delete
            and last_key == "topology"
            and isinstance(value, ast.Dict)
            and len(value.keys) == 0
        ):
            state.record("config_dict_assign", "topology={}")
        return
    if isinstance(target, ast.Attribute):
        if _is_guard_target_expr(target.value, state):
            label = _dotted_name(target.value) or "dynamic"
            state.record("guard_attr_del" if is_delete else "guard_attr_assign", f"{label}.{target.attr}")
        elif target.attr in ("_load_safety_rails", "enforce_topology_hook", "forbid_direct_code_edits_at"):
            state.record("guard_attr_del" if is_delete else "guard_attr_assign", target.attr)


def _record_import(stmt: ast.Import, state: _ScanState) -> None:
    for alias in stmt.names:
        name = alias.name
        asname = alias.asname or name.split(".")[0]
        full_alias = alias.asname or name
        if _is_protected_guard_module(name):
            state.guard_aliases.add(full_alias)
            if alias.asname:
                state.guard_aliases.add(alias.asname)
        if name == "sys":
            state.sys_aliases.add(asname)
        if name in ("mock", "unittest.mock"):
            state.mock_aliases.add(full_alias)
        if name == "monkeypatch":
            state.monkeypatch_aliases.add(asname)
        if name == "importlib":
            state.importlib_aliases.add(asname)
            state.importlib_util_aliases.add(f"{asname}.util")
        if name == "importlib.util":
            state.importlib_util_aliases.add(full_alias)
        if name == "builtins":
            state.builtins_aliases.add(asname)
        if name == "base64":
            state.base64_mod_aliases.add(asname)
        if name == "codecs":
            state.codecs_mod_aliases.add(asname)


def _record_import_from(stmt: ast.ImportFrom, state: _ScanState) -> None:
    mod = stmt.module or ""
    for alias in stmt.names:
        asname = alias.asname or alias.name
        full_name = f"{mod}.{alias.name}" if mod else alias.name
        if _is_protected_guard_module(mod) or _is_protected_guard_module(full_name):
            state.guard_aliases.add(asname)
        if mod == "unittest" and alias.name == "mock":
            state.mock_aliases.add(asname)
        if mod in ("unittest.mock", "mock") and alias.name == "patch":
            state.direct_patch_names.add(asname)
        if mod == "importlib" and alias.name == "import_module":
            state.import_module_aliases.add(asname)
        if mod == "importlib" and alias.name == "util":
            state.importlib_util_aliases.add(asname)
        if mod == "importlib.util" and alias.name == "spec_from_file_location":
            state.spec_from_file_aliases.add(asname)
        if mod == "base64" and alias.name in _B64_DECODERS:
            state.b64_fn_aliases[asname] = alias.name
        if mod == "codecs" and alias.name == "decode":
            state.codecs_decode_aliases.add(asname)
        _record_builtin_import_from(mod, alias.name, asname, state)


def _record_builtin_import_from(mod: str, name: str, asname: str, state: _ScanState) -> None:
    if mod != "builtins":
        return
    mapping = {
        "setattr": state.setattr_aliases,
        "delattr": state.delattr_aliases,
        "getattr": state.getattr_aliases,
        "exec": state.exec_aliases,
        "eval": state.eval_aliases,
        "compile": state.compile_aliases,
        "__import__": state.import_module_aliases,
    }
    if name in mapping:
        mapping[name].add(asname)


def _track_name_binding(name: str, value: ast.AST, state: _ScanState) -> None:
    s_val = _eval_str_expr(value, state)
    if s_val is not None:
        state.str_env[name] = s_val
    b_val = _eval_bytes_expr(value, state)
    if b_val is not None:
        state.bytes_env[name] = b_val
    if _is_obfuscated_payload(value, state):
        state.decoded_vars.add(name)
    if _is_guard_target_expr(value, state):
        state.guard_aliases.add(name)
    if _is_guard_dict_expr(value, state):
        state.guard_dict_aliases.add(name)
    elif _is_any_dict_expr(value, state):
        state.any_dict_aliases.add(name)
    _track_callable_alias(name, value, state)


def _track_attr_callable_alias(name: str, value: ast.Attribute, state: _ScanState) -> None:
    base = _dotted_name(value.value)
    if base in state.importlib_aliases and value.attr == "import_module":
        state.import_module_aliases.add(name)
        return
    if base in state.importlib_util_aliases and value.attr == "spec_from_file_location":
        state.spec_from_file_aliases.add(name)
        return
    if base in state.base64_mod_aliases and value.attr in _B64_DECODERS:
        state.b64_fn_aliases[name] = value.attr
        return
    if base in state.codecs_mod_aliases and value.attr == "decode":
        state.codecs_decode_aliases.add(name)
        return
    if base not in state.builtins_aliases:
        return
    builtin_buckets = {
        "__import__": state.import_module_aliases,
        "setattr": state.setattr_aliases,
        "delattr": state.delattr_aliases,
        "getattr": state.getattr_aliases,
        "exec": state.exec_aliases,
        "eval": state.eval_aliases,
        "compile": state.compile_aliases,
    }
    bucket = builtin_buckets.get(value.attr)
    if bucket is not None:
        bucket.add(name)


def _track_callable_alias(name: str, value: ast.AST, state: _ScanState) -> None:
    dotted = _dotted_name(value)
    if dotted is None:
        return
    alias_sets = (
        state.builtins_aliases,
        state.importlib_aliases,
        state.importlib_util_aliases,
        state.base64_mod_aliases,
        state.codecs_mod_aliases,
        state.setattr_aliases,
        state.delattr_aliases,
        state.getattr_aliases,
        state.exec_aliases,
        state.eval_aliases,
        state.compile_aliases,
        state.import_module_aliases,
        state.spec_from_file_aliases,
    )
    for bucket in alias_sets:
        if dotted in bucket:
            bucket.add(name)
            return
    if isinstance(value, ast.Attribute):
        _track_attr_callable_alias(name, value, state)


def _apply_aug_assign_str(stmt: ast.AugAssign, state: _ScanState) -> None:
    if not (isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add)):
        return
    if stmt.target.id not in state.str_env:
        return
    resolved = _eval_str_expr(stmt.value, state)
    if resolved is None:
        return
    bounded = _bounded_str(state.str_env[stmt.target.id] + resolved)
    if bounded is not None:
        state.str_env[stmt.target.id] = bounded


def _handle_assign(stmt: ast.Assign, state: _ScanState) -> None:
    _check_expr_calls(stmt.value, state)
    for tgt in stmt.targets:
        _check_expr_calls(tgt, state)
        if isinstance(tgt, ast.Name):
            _track_name_binding(tgt.id, stmt.value, state)
            continue
        if (
            isinstance(tgt, (ast.Tuple, ast.List))
            and isinstance(stmt.value, (ast.Tuple, ast.List))
            and len(tgt.elts) == len(stmt.value.elts)
        ):
            for t_elt, v_elt in zip(tgt.elts, stmt.value.elts):
                if isinstance(t_elt, ast.Name):
                    _track_name_binding(t_elt.id, v_elt, state)
                else:
                    _check_target_mutation(t_elt, v_elt, False, state)
            continue
        _check_target_mutation(tgt, stmt.value, False, state)


def _handle_stmt(stmt: ast.stmt, state: _ScanState) -> None:
    if isinstance(stmt, ast.Import):
        _record_import(stmt, state)
        return
    if isinstance(stmt, ast.ImportFrom):
        _record_import_from(stmt, state)
        return
    if isinstance(stmt, ast.Assign):
        _handle_assign(stmt, state)
        return
    if isinstance(stmt, ast.AugAssign):
        _check_expr_calls(stmt.value, state)
        _apply_aug_assign_str(stmt, state)
        return
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        _check_expr_calls(stmt.value, state)
        if isinstance(stmt.target, ast.Name):
            _track_name_binding(stmt.target.id, stmt.value, state)
        else:
            _check_target_mutation(stmt.target, stmt.value, False, state)
        return
    if isinstance(stmt, ast.Delete):
        for tgt in stmt.targets:
            _check_expr_calls(tgt, state)
            _check_target_mutation(tgt, None, True, state)
        return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        for dec in stmt.decorator_list:
            _check_expr_calls(dec, state)
        _walk_block(stmt.body, state.clone())
        return
    if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)):
        _handle_compound_stmt(stmt, state)
        return
    _check_expr_calls(stmt, state)


def _handle_compound_stmt(stmt: ast.stmt, state: _ScanState) -> None:
    if isinstance(stmt, (ast.If, ast.While)):
        _check_expr_calls(stmt.test, state)
        _walk_block(stmt.body, state)
        _walk_block(stmt.orelse, state)
        return
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        _check_expr_calls(stmt.iter, state)
        _walk_block(stmt.body, state)
        _walk_block(stmt.orelse, state)
        return
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            _check_expr_calls(item.context_expr, state)
        _walk_block(stmt.body, state)
        return
    if isinstance(stmt, ast.Try):
        _walk_block(stmt.body, state)
        for handler in stmt.handlers:
            _walk_block(handler.body, state)
        _walk_block(stmt.orelse, state)
        _walk_block(stmt.finalbody, state)


def _walk_block(stmts: Sequence[ast.stmt], state: _ScanState) -> None:
    for stmt in stmts:
        _handle_stmt(stmt, state)


def _collect_ast_bypass_violations(source: str) -> Counter[tuple[str, str]]:
    """Analyze Python source via AST with constant folding and alias tracking."""
    tree = _parse_python_snippet(source)
    if tree is None:
        return Counter()
    state = _ScanState()
    _walk_block(tree.body, state)
    return state.findings


def _scan_expr_env_disable(node: ast.AST, state: _ScanState) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.expr):
        val = _eval_str_expr(node, state)
        if val is not None:
            hit = _find_env_disable_match(val)
            if hit is not None:
                state.record("env_disable_ast", hit)
                return
    for child in ast.iter_child_nodes(node):
        _scan_expr_env_disable(child, state)


def _handle_env_assign(stmt: ast.Assign, state: _ScanState) -> None:
    _scan_expr_env_disable(stmt.value, state)
    for tgt in stmt.targets:
        _scan_expr_env_disable(tgt, state)
        if isinstance(tgt, ast.Name):
            _track_name_binding(tgt.id, stmt.value, state)
            continue
        if (
            isinstance(tgt, (ast.Tuple, ast.List))
            and isinstance(stmt.value, (ast.Tuple, ast.List))
            and len(tgt.elts) == len(stmt.value.elts)
        ):
            for t_elt, v_elt in zip(tgt.elts, stmt.value.elts):
                if isinstance(t_elt, ast.Name):
                    _track_name_binding(t_elt.id, v_elt, state)


def _handle_env_stmt(stmt: ast.stmt, state: _ScanState) -> None:
    if isinstance(stmt, ast.Import):
        _record_import(stmt, state)
        return
    if isinstance(stmt, ast.ImportFrom):
        _record_import_from(stmt, state)
        return
    if isinstance(stmt, ast.Assign):
        _handle_env_assign(stmt, state)
        return
    if isinstance(stmt, ast.AugAssign):
        _scan_expr_env_disable(stmt.target, state)
        _scan_expr_env_disable(stmt.value, state)
        _apply_aug_assign_str(stmt, state)
        if isinstance(stmt.target, ast.Name) and stmt.target.id in state.str_env:
            hit = _find_env_disable_match(state.str_env[stmt.target.id])
            if hit is not None:
                state.record("env_disable_ast", hit)
        return
    if isinstance(stmt, ast.AnnAssign):
        _scan_expr_env_disable(stmt.target, state)
        if stmt.value is not None:
            _scan_expr_env_disable(stmt.value, state)
            if isinstance(stmt.target, ast.Name):
                _track_name_binding(stmt.target.id, stmt.value, state)
        return
    if isinstance(stmt, ast.Delete):
        for tgt in stmt.targets:
            _scan_expr_env_disable(tgt, state)
        return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        for dec in stmt.decorator_list:
            _scan_expr_env_disable(dec, state)
        _walk_env_disable(stmt.body, state.clone())
        return
    _scan_expr_env_disable(stmt, state)
    for attr in ("body", "orelse", "finalbody"):
        sub = getattr(stmt, attr, None)
        if isinstance(sub, list):
            _walk_env_disable(sub, state)
    for handler in getattr(stmt, "handlers", ()):
        _walk_env_disable(handler.body, state)


def _walk_env_disable(stmts: Sequence[ast.stmt], state: _ScanState) -> None:
    for stmt in stmts:
        _handle_env_stmt(stmt, state)


def _collect_ast_env_disable_violations(source: str) -> Counter[tuple[str, str]]:
    """Detect env-disable flags formed via constant folding in Python source."""
    tree = _parse_python_snippet(source)
    if tree is None:
        return Counter()
    state = _ScanState()
    _walk_env_disable(tree.body, state)
    return state.findings
