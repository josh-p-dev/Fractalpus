"""AST public-surface extraction, signature comparison, and repo reference indexing."""

from __future__ import annotations

import ast
import os
from pathlib import Path

from ._common import (
    ClassInfo,
    CliSurface,
    FuncSignature,
    ModuleSurface,
    ParamInfo,
    _EXCLUDED_WALK_DIRS,
    _MAX_REF_LIST,
    _facade_attr,
    _norm_rel,
)


def _safe_unparse(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    try:
        return ast.unparse(node)
    except Exception:
        return "<expr>"


def _extract_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> FuncSignature:
    safe_unparse = _facade_attr("_safe_unparse", _safe_unparse)
    args_node = node.args
    pos_all = list(args_node.posonlyargs) + list(args_node.args)
    defaults = list(args_node.defaults)
    pad = len(pos_all) - len(defaults)
    default_map: dict[int, ast.expr | None] = {}
    for idx in range(len(pos_all)):
        default_map[idx] = defaults[idx - pad] if idx >= pad else None

    posonly_info: list[ParamInfo] = []
    for idx, arg in enumerate(args_node.posonlyargs):
        dnode = default_map[idx]
        posonly_info.append(ParamInfo(arg.arg, dnode is not None, safe_unparse(dnode)))

    reg_info: list[ParamInfo] = []
    offset = len(args_node.posonlyargs)
    for idx, arg in enumerate(args_node.args):
        dnode = default_map[offset + idx]
        reg_info.append(ParamInfo(arg.arg, dnode is not None, safe_unparse(dnode)))

    kwonly_info: list[ParamInfo] = []
    for arg, dnode in zip(args_node.kwonlyargs, args_node.kw_defaults):
        kwonly_info.append(ParamInfo(arg.arg, dnode is not None, safe_unparse(dnode)))

    return FuncSignature(
        name=node.name,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        posonlyargs=tuple(posonly_info),
        args=tuple(reg_info),
        vararg=args_node.vararg.arg if args_node.vararg else None,
        kwonlyargs=tuple(kwonly_info),
        kwarg=args_node.kwarg.arg if args_node.kwarg else None,
    )


def _extract_str_constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _extract_cli_surface(tree: ast.AST) -> CliSurface:
    extract_str_constant = _facade_attr("_extract_str_constant", _extract_str_constant)
    cli = CliSurface()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr == "add_parser":
            cmd: str | None = None
            if node.args:
                cmd = extract_str_constant(node.args[0])
            if cmd is None:
                for kw in node.keywords:
                    if kw.arg == "name":
                        cmd = extract_str_constant(kw.value)
                        break
            if cmd:
                cli.subcommands.add(cmd)
            for kw in node.keywords:
                if kw.arg == "aliases" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                    for elt in kw.value.elts:
                        alias = extract_str_constant(elt)
                        if alias:
                            cli.subcommands.add(alias)
        elif func.attr == "add_argument":
            for pos_arg in node.args:
                val = extract_str_constant(pos_arg)
                if val and val.startswith("-"):
                    cli.flags.add(val)
    return cli


def extract_module_surface(source: str) -> ModuleSurface:
    """Parse Python source into public functions, classes/methods, and argparse CLI surface."""
    extract_cli_surface = _facade_attr("_extract_cli_surface", _extract_cli_surface)
    extract_func_signature = _facade_attr("_extract_func_signature", _extract_func_signature)
    tree = ast.parse(source)
    surface = ModuleSurface(cli=extract_cli_surface(tree))
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not stmt.name.startswith("_"):
                surface.functions[stmt.name] = extract_func_signature(stmt)
        elif isinstance(stmt, ast.ClassDef):
            if not stmt.name.startswith("_"):
                cls_info = ClassInfo(name=stmt.name)
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not item.name.startswith("_") or item.name == "__init__":
                            cls_info.methods[item.name] = extract_func_signature(item)
                surface.classes[stmt.name] = cls_info
    return surface


def _compare_signatures(old: FuncSignature, new: FuncSignature) -> list[str]:
    """Return human-readable breaking signature changes from old -> new."""
    reasons: list[str] = []
    if old.is_async != new.is_async:
        reasons.append(
            f"async mismatch ({'async def' if old.is_async else 'def'} -> {'async def' if new.is_async else 'def'})"
        )

    old_pos = list(old.posonlyargs) + list(old.args)
    new_pos = list(new.posonlyargs) + list(new.args)
    old_pos_by_name = {p.name: (i, p) for i, p in enumerate(old_pos)}
    new_pos_by_name = {p.name: (i, p) for i, p in enumerate(new_pos)}

    # Check positional arity and parameter renames/removals/defaults.
    if len(new_pos) < len(old_pos):
        missing = [p.name for p in old_pos if p.name not in new_pos_by_name]
        if missing:
            reasons.append(f"removed parameter(s): {', '.join(missing)}")
        else:
            reasons.append(f"positional arity decreased ({len(old_pos)} -> {len(new_pos)})")
    else:
        for i, old_p in enumerate(old_pos):
            new_p = new_pos[i]
            if old_p.name != new_p.name:
                reasons.append(f"parameter #{i + 1} renamed ('{old_p.name}' -> '{new_p.name}')")
            elif old_p.has_default and not new_p.has_default:
                reasons.append(f"parameter '{old_p.name}' became required (default removed)")
            elif old_p.has_default and new_p.has_default and old_p.default_repr != new_p.default_repr:
                reasons.append(
                    f"parameter '{old_p.name}' default changed ({old_p.default_repr} -> {new_p.default_repr})"
                )
        for new_p in new_pos[len(old_pos):]:
            if not new_p.has_default:
                reasons.append(f"added required parameter '{new_p.name}'")

    # Check positional-only promotion breaking keyword callers (including kwonly -> posonly).
    old_posonly_names = {p.name for p in old.posonlyargs}
    new_posonly_names = {p.name for p in new.posonlyargs}
    old_kw = {p.name: p for p in old.kwonlyargs}
    new_kw = {p.name: p for p in new.kwonlyargs}
    old_kw_capable = set(old_pos_by_name) | set(old_kw)
    newly_posonly = sorted((new_posonly_names - old_posonly_names) & old_kw_capable)
    if newly_posonly:
        reasons.append(f"parameter(s) became positional-only: {', '.join(newly_posonly)}")

    # Check keyword-only parameters (including kwonly -> positional migration).
    for name, old_p in sorted(old_kw.items()):
        if name not in new_kw and name not in new_pos_by_name:
            reasons.append(f"removed keyword-only parameter '{name}'")
        elif name in new_kw:
            new_p = new_kw[name]
            if old_p.has_default and not new_p.has_default:
                reasons.append(f"keyword-only parameter '{name}' became required")
            elif old_p.has_default and new_p.has_default and old_p.default_repr != new_p.default_repr:
                reasons.append(
                    f"keyword-only parameter '{name}' default changed ({old_p.default_repr} -> {new_p.default_repr})"
                )
        elif name in new_pos_by_name:
            _, new_p = new_pos_by_name[name]
            if old_p.has_default and not new_p.has_default:
                reasons.append(f"keyword-only parameter '{name}' became required")
            elif old_p.has_default and new_p.has_default and old_p.default_repr != new_p.default_repr:
                reasons.append(
                    f"keyword-only parameter '{name}' default changed ({old_p.default_repr} -> {new_p.default_repr})"
                )
    for name, new_p in sorted(new_kw.items()):
        if name not in old_kw and name not in old_pos_by_name and not new_p.has_default:
            reasons.append(f"added required keyword-only parameter '{name}'")

    # Check variadics.
    if old.vararg is not None and new.vararg is None:
        reasons.append(f"removed *{old.vararg}")
    if old.kwarg is not None and new.kwarg is None:
        reasons.append(f"removed **{old.kwarg}")

    return reasons


def _module_name_candidates(rel_path: str) -> set[str]:
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    norm = norm_rel(rel_path)
    if not norm.endswith(".py"):
        return set()
    no_ext = norm[:-3]
    parts = [p for p in no_ext.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    cands: set[str] = {parts[-1], ".".join(parts)}
    for i in range(1, len(parts)):
        cands.add(".".join(parts[i:]))
    return cands


def _build_repo_reference_index(
    repo_dir: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Scan all .py files in repo_dir for symbol and module references.

    Returns:
        symbol_refs: mapping symbol name -> set of rel_paths referencing/importing it.
        module_refs: mapping module/dotted name -> set of rel_paths importing it.
    """
    excluded_walk_dirs = _facade_attr("_EXCLUDED_WALK_DIRS", _EXCLUDED_WALK_DIRS)
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    symbol_refs: dict[str, set[str]] = {}
    module_refs: dict[str, set[str]] = {}

    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in excluded_walk_dirs]
        for fname in files:
            if not fname.endswith(".py"):
                continue
            fpath = Path(root) / fname
            rel = norm_rel(str(fpath.relative_to(repo_dir)))
            try:
                src = fpath.read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(src, filename=rel)
            except (OSError, SyntaxError):
                continue

            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    if node.module:
                        module_refs.setdefault(node.module, set()).add(rel)
                        stem = node.module.rsplit(".", 1)[-1]
                        module_refs.setdefault(stem, set()).add(rel)
                    for alias in node.names:
                        if alias.name != "*":
                            symbol_refs.setdefault(alias.name, set()).add(rel)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        module_refs.setdefault(alias.name, set()).add(rel)
                        stem = alias.name.rsplit(".", 1)[-1]
                        module_refs.setdefault(stem, set()).add(rel)
                        symbol_refs.setdefault(stem, set()).add(rel)
                elif isinstance(node, ast.Name):
                    symbol_refs.setdefault(node.id, set()).add(rel)
                elif isinstance(node, ast.Attribute):
                    symbol_refs.setdefault(node.attr, set()).add(rel)

    return symbol_refs, module_refs


def _other_refs(mapping: dict[str, set[str]], name: str, self_rel: str) -> list[str]:
    max_ref_list = _facade_attr("_MAX_REF_LIST", _MAX_REF_LIST)
    refs = mapping.get(name, set())
    return sorted(r for r in refs if r != self_rel)[:max_ref_list]
