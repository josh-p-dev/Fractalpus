"""Layer 2: AST symbol, import, call, and dynamic-loader scanning."""

from __future__ import annotations

import ast
import hashlib
from collections.abc import Iterable
from pathlib import Path

from .constants_cell import (
    _CONST_RE,
    _DOTTED_NAME_RE,
    _MAX_SIGNATURE_LEN,
    _ParsedFile,
    _ParsedSymbol,
    _RawEdge,
    _strip_leading_dot_slash,
    classify_semantic_role,
    compute_ast_sha256,
)


def _truncate(text: str, limit: int = _MAX_SIGNATURE_LEN) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 3] + "..."


def _safe_unparse(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except (TypeError, ValueError, AttributeError, RecursionError):
        return ""


def _func_full_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = _safe_unparse(node.args)
    sig = f"{prefix} {node.name}({args_str})"
    if node.returns is not None:
        ret_str = _safe_unparse(node.returns)
        if ret_str:
            sig = f"{sig} -> {ret_str}"
    return " ".join(sig.split())


def _func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    return _truncate(_func_full_signature(node))


def _class_full_signature(node: ast.ClassDef) -> str:
    if node.bases:
        bases = ", ".join(_safe_unparse(b) for b in node.bases if _safe_unparse(b))
        if bases:
            return " ".join(f"class {node.name}({bases})".split())
    return " ".join(f"class {node.name}".split())


def _class_signature(node: ast.ClassDef) -> str:
    return _truncate(_class_full_signature(node))


def _assign_full_signature(name: str, value: ast.AST | None, annotation: ast.AST | None) -> str:
    parts = [name]
    if annotation is not None:
        ann = _safe_unparse(annotation)
        if ann:
            parts[0] = f"{name}: {ann}"
    if value is not None:
        val = _safe_unparse(value)
        if val:
            parts.append(f"= {val}")
    return " ".join(" ".join(parts).split())


def _assign_signature(name: str, value: ast.AST | None, annotation: ast.AST | None) -> str:
    return _truncate(_assign_full_signature(name, value, annotation))


def _iter_target_names(target: ast.AST) -> Iterable[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_target_names(elt)


def _callee_dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return ".".join(parts)
    return None


def _collect_import_aliases_in_body(
    nodes: Iterable[ast.AST],
) -> dict[str, tuple[str, str]]:
    """Collect import aliases within a scope in source order without descending into nested defs/classes."""
    aliases: dict[str, tuple[str, str]] = {}
    stack: list[ast.AST] = list(reversed(list(nodes)))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases[local] = (alias.name, "module")
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if node.module:
                    to_name = f"{prefix}.{alias.name}"
                else:
                    to_name = f"{prefix}{alias.name}"
                aliases[local] = (to_name, "symbol_or_module")
        else:
            stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return aliases


def _collect_scoped_import_aliases(
    tree: ast.Module,
    rel_path: str,
) -> dict[str, dict[str, tuple[str, str]]]:
    """Collect import aliases keyed by scope qual_id."""
    scoped: dict[str, dict[str, tuple[str, str]]] = {}
    mod_aliases = _collect_import_aliases_in_body(tree.body)
    if mod_aliases:
        scoped[f"{rel_path}::<module>"] = mod_aliases
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_aliases = _collect_import_aliases_in_body(node.body)
            if fn_aliases:
                scoped[f"{rel_path}::{node.name}"] = fn_aliases
        elif isinstance(node, ast.ClassDef):
            cls_aliases = _collect_import_aliases_in_body(node.body)
            if cls_aliases:
                scoped[f"{rel_path}::{node.name}"] = cls_aliases
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_aliases = _collect_import_aliases_in_body(item.body)
                    if m_aliases:
                        scoped[f"{rel_path}::{node.name}.{item.name}"] = m_aliases
    return scoped


def _collect_calls_in_body(
    nodes: Iterable[ast.AST],
    from_qual: str,
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
) -> None:
    """Walk statements inside a scope without descending into nested defs/classes."""
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            dotted = _callee_dotted_name(node.func)
            if dotted:
                key = (from_qual, dotted, "call", getattr(node, "lineno", 1))
                if key not in seen:
                    seen.add(key)
                    edges_out.append(_RawEdge(*key))
        stack.extend(ast.iter_child_nodes(node))


def _collect_imports_in_body(
    nodes: Iterable[ast.AST],
    from_qual: str,
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
) -> None:
    """Walk statements inside a scope for imports without descending into nested defs/classes."""
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Import):
            lineno = getattr(node, "lineno", 1)
            for alias in node.names:
                key = (from_qual, alias.name, "import", lineno)
                if key not in seen:
                    seen.add(key)
                    edges_out.append(_RawEdge(*key))
        elif isinstance(node, ast.ImportFrom):
            lineno = getattr(node, "lineno", 1)
            prefix = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    to_name = prefix
                elif node.module:
                    to_name = f"{prefix}.{alias.name}"
                else:
                    to_name = f"{prefix}{alias.name}"
                if to_name:
                    key = (from_qual, to_name, "import", lineno)
                    if key not in seen:
                        seen.add(key)
                        edges_out.append(_RawEdge(*key))
        else:
            stack.extend(ast.iter_child_nodes(node))


def _parse_file_parent_depth(
    node: ast.AST,
    parent_depths: dict[str, int],
) -> int | None:
    """Return how many ``.parent`` steps above ``__file__`` ``node`` represents, or None."""
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return 0
        return parent_depths.get(node.id)
    if isinstance(node, ast.Call):
        callee = _callee_dotted_name(node.func)
        if callee in ("Path", "pathlib.Path") and len(node.args) == 1 and not node.keywords:
            return _parse_file_parent_depth(node.args[0], parent_depths)
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("resolve", "absolute")
            and not node.args
        ):
            return _parse_file_parent_depth(node.func.value, parent_depths)
        return None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        inner = _parse_file_parent_depth(node.value, parent_depths)
        return inner + 1 if inner is not None else None
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
        and not isinstance(node.slice.value, bool)
        and node.slice.value >= 0
    ):
        inner = _parse_file_parent_depth(node.value.value, parent_depths)
        return inner + 1 + node.slice.value if inner is not None else None
    return None


def _resolve_relative_from_depth(
    from_rel: str,
    depth: int,
    segments: list[str],
) -> str | None:
    """Join ``segments`` onto the directory ``depth`` parents above ``from_rel``."""
    from_parts = from_rel.split("/")
    if depth <= 0 or depth > len(from_parts):
        return None
    base = list(from_parts[: len(from_parts) - depth])
    for seg in segments:
        norm_seg = seg.replace("\\", "/")
        for part in norm_seg.split("/"):
            if not part or part == ".":
                continue
            if part == "..":
                if not base:
                    return None
                base.pop()
            else:
                base.append(part)
    if not base:
        return None
    return "/".join(base)


def _extract_div_chain(node: ast.AST) -> list[ast.AST]:
    """Flatten left-associative ``BinOp(Div)`` expressions into operand list."""
    parts: list[ast.AST] = []
    cur: ast.AST = node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        parts.append(cur.right)
        cur = cur.left
    parts.append(cur)
    parts.reverse()
    return parts


def _extract_str_segment(
    node: ast.AST,
    path_bindings: dict[str, str],
) -> str | None:
    """Extract a static string path segment from a literal, ``str(...)``, or bound name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in path_bindings:
        return path_bindings[node.id]
    if (
        isinstance(node, ast.Call)
        and _callee_dotted_name(node.func) == "str"
        and len(node.args) == 1
        and not node.keywords
    ):
        return _extract_str_segment(node.args[0], path_bindings)
    return None


def _extract_py_path_from_expr(
    node: ast.AST,
    from_rel: str,
    path_bindings: dict[str, str],
    parent_depths: dict[str, int],
) -> str | None:
    """Statically resolve a ``.py`` path expression for dynamic loader edge extraction."""
    if isinstance(node, ast.Name):
        return path_bindings.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        norm = _strip_leading_dot_slash(node.value)
        if norm.endswith(".py"):
            return norm
        return None
    if isinstance(node, ast.Call):
        callee = _callee_dotted_name(node.func)
        if callee in ("Path", "pathlib.Path", "str") and len(node.args) == 1 and not node.keywords:
            return _extract_py_path_from_expr(
                node.args[0], from_rel, path_bindings, parent_depths
            )
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("resolve", "absolute")
            and not node.args
        ):
            return _extract_py_path_from_expr(
                node.func.value, from_rel, path_bindings, parent_depths
            )
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        chain = _extract_div_chain(node)
        base = chain[0]
        rest = chain[1:]
        literal_segs: list[str] = []
        for seg_node in rest:
            seg = _extract_str_segment(seg_node, path_bindings)
            if seg is None:
                return None
            literal_segs.append(seg)
        depth = _parse_file_parent_depth(base, parent_depths)
        if depth is not None:
            resolved = _resolve_relative_from_depth(from_rel, depth, literal_segs)
            if resolved and resolved.endswith(".py"):
                return resolved
            return None
        base_str = _extract_str_segment(base, path_bindings)
        if base_str is not None:
            joined = _strip_leading_dot_slash(
                "/".join([base_str.strip("/"), *(s.strip("/") for s in literal_segs if s.strip("/"))])
            )
            return joined if joined.endswith(".py") else None
        # Arbitrary root variable (e.g. REPO_ROOT / "scripts" / "ci_router.py")
        joined = _strip_leading_dot_slash(
            "/".join(s.strip("/") for s in literal_segs if s.strip("/"))
        )
        return joined if joined.endswith(".py") else None
    return None


def _get_call_arg(
    call: ast.Call,
    index: int,
    *kw_names: str,
) -> ast.AST | None:
    if len(call.args) > index:
        return call.args[index]
    for kw in call.keywords:
        if kw.arg in kw_names:
            return kw.value
    return None


def _record_dynamic_loader_call(
    call: ast.Call,
    from_qual: str,
    from_rel: str,
    path_bindings: dict[str, str],
    parent_depths: dict[str, int],
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
) -> None:
    dotted = _callee_dotted_name(call.func)
    if not dotted:
        return
    lineno = getattr(call, "lineno", 1)

    if dotted == "spec_from_file_location" or dotted.endswith(".spec_from_file_location"):
        name_arg = _get_call_arg(call, 0, "name")
        path_arg = _get_call_arg(call, 1, "location")
        resolved_path = (
            _extract_py_path_from_expr(path_arg, from_rel, path_bindings, parent_depths)
            if path_arg is not None
            else None
        )
        if resolved_path is not None:
            key = (from_qual, resolved_path, "import", lineno)
            if key not in seen:
                seen.add(key)
                edges_out.append(_RawEdge(*key))
            return
        if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
            name_str = name_arg.value.strip()
            if _DOTTED_NAME_RE.fullmatch(name_str):
                key = (from_qual, name_str, "import", lineno)
                if key not in seen:
                    seen.add(key)
                    edges_out.append(_RawEdge(*key))
        return

    if dotted == "load_sibling_module" or dotted.endswith(".load_sibling_module"):
        mod_arg = _get_call_arg(call, 0, "module_name", "name")
        if isinstance(mod_arg, ast.Constant) and isinstance(mod_arg.value, str):
            mod_name = mod_arg.value.strip()
            mod_name = mod_name.removesuffix(".py")
            if _DOTTED_NAME_RE.fullmatch(mod_name):
                for target in (f".{mod_name}", mod_name):
                    key = (from_qual, target, "import", lineno)
                    if key not in seen:
                        seen.add(key)
                        edges_out.append(_RawEdge(*key))


def _collect_scope_data_in_body(
    nodes: Iterable[ast.AST],
    from_qual: str,
    from_rel: str,
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
    base_path_bindings: dict[str, str] | None = None,
    base_parent_depths: dict[str, int] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, str], dict[str, int]]:
    """Single-pass scope walker collecting imports, aliases, calls, and dynamic loader edges."""
    aliases: dict[str, tuple[str, str]] = {}
    path_bindings = dict(base_path_bindings) if base_path_bindings else {}
    parent_depths = dict(base_parent_depths) if base_parent_depths else {}
    stack: list[ast.AST] = list(reversed(list(nodes)))
    append_edge = edges_out.append
    seen_add = seen.add
    iter_children = ast.iter_child_nodes

    while stack:
        node = stack.pop()
        ntype = type(node)
        if ntype is ast.FunctionDef or ntype is ast.AsyncFunctionDef or ntype is ast.ClassDef:
            continue
        if ntype is ast.Import:
            lineno = getattr(node, "lineno", 1)
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases[local] = (alias.name, "module")
                key = (from_qual, alias.name, "import", lineno)
                if key not in seen:
                    seen_add(key)
                    append_edge(_RawEdge(*key))
            continue
        if ntype is ast.ImportFrom:
            lineno = getattr(node, "lineno", 1)
            prefix = "." * node.level + (node.module or "")
            mod = node.module
            for alias in node.names:
                aname = alias.name
                if aname == "*":
                    to_name = prefix
                else:
                    local = alias.asname or aname
                    if mod:
                        to_name = f"{prefix}.{aname}"
                    else:
                        to_name = f"{prefix}{aname}"
                    aliases[local] = (to_name, "symbol_or_module")
                if to_name:
                    key = (from_qual, to_name, "import", lineno)
                    if key not in seen:
                        seen_add(key)
                        append_edge(_RawEdge(*key))
            continue
        if ntype is ast.Call:
            dotted = _callee_dotted_name(node.func)
            if dotted:
                key = (from_qual, dotted, "call", getattr(node, "lineno", 1))
                if key not in seen:
                    seen_add(key)
                    append_edge(_RawEdge(*key))
                if dotted in ("spec_from_file_location", "load_sibling_module") or dotted.endswith(
                    (".spec_from_file_location", ".load_sibling_module")
                ):
                    _record_dynamic_loader_call(
                        node, from_qual, from_rel, path_bindings, parent_depths, edges_out, seen
                    )
        elif ntype is ast.Assign and node.value is not None:
            resolved_path = _extract_py_path_from_expr(
                node.value, from_rel, path_bindings, parent_depths
            )
            depth = _parse_file_parent_depth(node.value, parent_depths)
            if resolved_path is not None or depth is not None:
                for target in node.targets:
                    if type(target) is ast.Name:
                        if resolved_path is not None:
                            path_bindings[target.id] = resolved_path
                        if depth is not None:
                            parent_depths[target.id] = depth
        elif ntype is ast.AnnAssign and node.value is not None and type(node.target) is ast.Name:
            resolved_path = _extract_py_path_from_expr(
                node.value, from_rel, path_bindings, parent_depths
            )
            depth = _parse_file_parent_depth(node.value, parent_depths)
            if resolved_path is not None:
                path_bindings[node.target.id] = resolved_path
            if depth is not None:
                parent_depths[node.target.id] = depth

        children = list(iter_children(node))
        if children:
            children.reverse()
            stack.extend(children)

    return aliases, path_bindings, parent_depths


def _parse_python_file_with_error(
    full_path: Path,
    rel_path: str,
    *,
    raw_bytes: bytes | None = None,
    mtime_ns: int | None = None,
) -> tuple[_ParsedFile | None, str | None]:
    """Parse a Python source file into symbols, raw edges, and metadata, returning any error."""
    try:
        if mtime_ns is None:
            mtime_ns = full_path.stat().st_mtime_ns
        if raw_bytes is None:
            raw_bytes = full_path.read_bytes()
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return None, f"{type(exc).__name__}: {exc}"

    content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    ast_sha256 = compute_ast_sha256(tree)
    module_qual = f"{rel_path}::<module>"

    symbols: list[_ParsedSymbol] = []
    edges: list[_RawEdge] = []
    seen_edges: set[tuple[str, str, str, int]] = set()
    seen_symbols: set[str] = set()

    def add_symbol(
        qual_id: str,
        name: str,
        kind: str,
        node: ast.AST,
        signature: str,
        full_signature: str = "",
    ) -> None:
        if qual_id in seen_symbols:
            return
        seen_symbols.add(qual_id)
        line = getattr(node, "lineno", 1)
        end_line = getattr(node, "end_lineno", None) or line
        symbols.append(
            _ParsedSymbol(
                qual_id=qual_id,
                rel_path=rel_path,
                name=name,
                kind=kind,
                line=line,
                end_line=end_line,
                ast_hash=compute_ast_sha256(node),
                signature=signature,
                semantic_role=classify_semantic_role(name, kind),
                full_signature=full_signature or signature,
            )
        )

    import_aliases: dict[str, dict[str, tuple[str, str]]] = {}
    mod_aliases, mod_path_bindings, mod_parent_depths = _collect_scope_data_in_body(
        tree.body, module_qual, rel_path, edges, seen_edges
    )
    if mod_aliases:
        import_aliases[module_qual] = mod_aliases

    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            qual_id = f"{rel_path}::{node.name}"
            full_sig = _func_full_signature(node)
            add_symbol(qual_id, node.name, "function", node, _truncate(full_sig), full_sig)
            fn_aliases, _, _ = _collect_scope_data_in_body(
                node.body, qual_id, rel_path, edges, seen_edges, mod_path_bindings, mod_parent_depths
            )
            if fn_aliases:
                import_aliases[qual_id] = fn_aliases
        elif isinstance(node, ast.AsyncFunctionDef):
            qual_id = f"{rel_path}::{node.name}"
            full_sig = _func_full_signature(node)
            add_symbol(qual_id, node.name, "async_function", node, _truncate(full_sig), full_sig)
            fn_aliases, _, _ = _collect_scope_data_in_body(
                node.body, qual_id, rel_path, edges, seen_edges, mod_path_bindings, mod_parent_depths
            )
            if fn_aliases:
                import_aliases[qual_id] = fn_aliases
        elif isinstance(node, ast.ClassDef):
            cls_qual = f"{rel_path}::{node.name}"
            full_sig = _class_full_signature(node)
            add_symbol(cls_qual, node.name, "class", node, _truncate(full_sig), full_sig)
            cls_aliases, cls_path_bindings, cls_parent_depths = _collect_scope_data_in_body(
                node.body, cls_qual, rel_path, edges, seen_edges, mod_path_bindings, mod_parent_depths
            )
            if cls_aliases:
                import_aliases[cls_qual] = cls_aliases
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    m_qual = f"{rel_path}::{node.name}.{item.name}"
                    m_full_sig = _func_full_signature(item)
                    add_symbol(m_qual, item.name, "method", item, _truncate(m_full_sig), m_full_sig)
                    m_aliases, _, _ = _collect_scope_data_in_body(
                        item.body, m_qual, rel_path, edges, seen_edges, cls_path_bindings, cls_parent_depths
                    )
                    if m_aliases:
                        import_aliases[m_qual] = m_aliases
                elif isinstance(item, ast.AsyncFunctionDef):
                    m_qual = f"{rel_path}::{node.name}.{item.name}"
                    m_full_sig = _func_full_signature(item)
                    add_symbol(m_qual, item.name, "async_method", item, _truncate(m_full_sig), m_full_sig)
                    m_aliases, _, _ = _collect_scope_data_in_body(
                        item.body, m_qual, rel_path, edges, seen_edges, cls_path_bindings, cls_parent_depths
                    )
                    if m_aliases:
                        import_aliases[m_qual] = m_aliases
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _iter_target_names(target):
                    if name.startswith("__") and name.endswith("__"):
                        continue
                    kind = "constant" if _CONST_RE.fullmatch(name) else "variable"
                    qual_id = f"{rel_path}::{name}"
                    full_sig = _assign_full_signature(name, node.value, None)
                    add_symbol(qual_id, name, kind, node, _truncate(full_sig), full_sig)
        elif isinstance(node, ast.AnnAssign):
            for name in _iter_target_names(node.target):
                if name.startswith("__") and name.endswith("__"):
                    continue
                kind = "constant" if _CONST_RE.fullmatch(name) else "variable"
                qual_id = f"{rel_path}::{name}"
                full_sig = _assign_full_signature(name, node.value, node.annotation)
                add_symbol(
                    qual_id,
                    name,
                    kind,
                    node,
                    _truncate(full_sig),
                    full_sig,
                )

    edges.sort(key=lambda e: (e.from_qual, e.kind, e.line, e.to_name))

    return (
        _ParsedFile(
            rel_path=rel_path,
            mtime_ns=mtime_ns,
            content_sha256=content_sha256,
            ast_sha256=ast_sha256,
            symbols=tuple(symbols),
            edges=tuple(edges),
            import_aliases=import_aliases,
        ),
        None,
    )


def _parse_python_file(
    full_path: Path,
    rel_path: str,
    *,
    raw_bytes: bytes | None = None,
    mtime_ns: int | None = None,
) -> _ParsedFile | None:
    """Parse a Python source file into symbols, raw edges, and metadata."""
    parsed, _err = _parse_python_file_with_error(
        full_path, rel_path, raw_bytes=raw_bytes, mtime_ns=mtime_ns
    )
    return parsed


def _read_import_aliases_from_disk(
    full_path: Path, rel_path: str
) -> dict[str, dict[str, tuple[str, str]]]:
    """Lightweight AST read to recover scoped import aliases for call re-resolution."""
    try:
        source = full_path.read_bytes().decode("utf-8")
        tree = ast.parse(source, filename=str(full_path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return {}
    return _collect_scoped_import_aliases(tree, rel_path)
