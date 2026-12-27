"""Data models, AST parsing, bound-name extraction, and shared-line detection."""

from __future__ import annotations

import ast
from dataclasses import dataclass


@dataclass(frozen=True)
class SemanticMergeResult:
    """Immutable outcome of a 3-way semantic Python AST merge."""

    merged: bool
    merged_source: str | None
    conflicts: tuple[str, ...]
    resolved_symbols: tuple[str, ...]
    telemetry_emitted: bool = False
    merged_imports: tuple[str, ...] = ()
    merged_dunder_all: tuple[str, ...] = ()
    strategy: str = "ast_3way"


@dataclass(frozen=True)
class _DefRecord:
    name: str
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    source_slice: str
    ast_dump: str


@dataclass(frozen=True)
class _ImportItem:
    kind: str  # "import" or "from"
    level: int
    module: str
    name: str
    asname: str | None

    @property
    def is_future(self) -> bool:
        return self.kind == "from" and self.level == 0 and self.module == "__future__"

    @property
    def local_name(self) -> str:
        if self.name == "*":
            return "*"
        if self.asname:
            return self.asname
        if self.kind == "import":
            return self.name.split(".", 1)[0]
        return self.name

    @property
    def is_dotted_bare_import(self) -> bool:
        return self.kind == "import" and self.asname is None and "." in self.name

    def format_stmt(self) -> str:
        if self.kind == "import":
            return f"import {self.name} as {self.asname}" if self.asname else f"import {self.name}"
        dots = "." * self.level
        target = f"{dots}{self.module}"
        if self.asname:
            return f"from {target} import {self.name} as {self.asname}"
        return f"from {target} import {self.name}"

    def sort_key(self) -> tuple[int, int, str, str, str]:
        return (
            0 if self.kind == "import" else 1,
            self.level,
            self.module,
            self.name,
            self.asname or "",
        )


@dataclass(frozen=True)
class _DunderAllInfo:
    present: bool
    is_literal: bool
    entries: tuple[str, ...]
    container: str  # "list" or "tuple"
    position: str  # "before_defs" or "after_defs"
    raw_dump: str
    raw_source: str


@dataclass(frozen=True)
class _VarStmt:
    name: str
    node: ast.stmt
    source_slice: str
    ast_dump: str


@dataclass(frozen=True)
class _BoundNameEntry:
    name: str
    category: str  # "import", "future_import", "var", "dunder_all", "def", "class"
    binding_key: str
    is_dotted_bare_import: bool = False


@dataclass(frozen=True)
class _BodyItem:
    key: str
    kind: str  # "def", "var", "dunder_all", "other"
    source_slice: str
    ast_dump: str
    node: ast.stmt


@dataclass
class _ParsedModule:
    label: str
    source: str
    lines: list[str]
    tree: ast.Module
    docstring_slice: str | None
    future_imports: list[_ImportItem]
    imports: list[_ImportItem]
    dunder_all: _DunderAllInfo
    dunder_all_count: int
    defs: dict[str, _DefRecord]
    def_order: list[str]
    duplicate_defs: list[str]
    vars: dict[str, _VarStmt]
    var_order: list[str]
    all_var_stmts: list[_VarStmt]
    duplicate_vars: list[str]
    other_stmts: list[tuple[ast.stmt, str, str]]  # (node, source_slice, ast_dump)
    body_items: list[_BodyItem]
    bound_names: dict[str, list[_BoundNameEntry]]
    shared_line_detail: str | None = None


def _node_span(node: ast.stmt) -> tuple[int, int]:
    """Return 1-indexed inclusive ``(start_line, end_line)`` including decorators."""
    decorators = getattr(node, "decorator_list", ())
    start = min([node.lineno] + [d.lineno for d in decorators]) if decorators else node.lineno
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return start, end


def _slice_node(lines: list[str], node: ast.stmt) -> str:
    start, end = _node_span(node)
    return "\n".join(lines[start - 1 : end])


def _is_module_docstring(idx: int, node: ast.stmt) -> bool:
    return (
        idx == 0
        and isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_dunder_all_stmt(node: ast.stmt) -> ast.expr | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == "__all__":
            return node.value
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        if node.target.id == "__all__" and node.value is not None:
            return node.value
    return None


def _is_single_name_var(node: ast.stmt) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id != "__all__":
            return target.id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        if node.target.id != "__all__":
            return node.target.id
    return None


def _extract_target_names(target: ast.AST) -> list[str]:
    """Extract all variable names bound by an assignment target."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_extract_target_names(elt))
        return names
    if isinstance(target, ast.Starred):
        return _extract_target_names(target.value)
    return []


def _record_bound_names(
    bound_names: dict[str, list[_BoundNameEntry]],
    node: ast.stmt,
    dump: str,
) -> None:
    """Record all top-level bound names introduced or mutated by ``node``."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname if alias.asname else alias.name.split(".", 1)[0]
            is_bare_dotted = alias.asname is None and "." in alias.name
            key = f"import:{alias.name}:{alias.asname or ''}"
            bound_names.setdefault(local, []).append(
                _BoundNameEntry(local, "import", key, is_dotted_bare_import=is_bare_dotted)
            )
        return

    if isinstance(node, ast.ImportFrom):
        mod = node.module or ""
        is_future = node.level == 0 and mod == "__future__"
        category = "future_import" if is_future else "import"
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname if alias.asname else alias.name
            key = f"{category}:{'.' * node.level}{mod}:{alias.name}:{alias.asname or ''}"
            bound_names.setdefault(local, []).append(_BoundNameEntry(local, category, key))
        return

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        bound_names.setdefault(node.name, []).append(
            _BoundNameEntry(node.name, "def", f"def:{node.name}:{dump}")
        )
        return

    if isinstance(node, ast.ClassDef):
        bound_names.setdefault(node.name, []).append(
            _BoundNameEntry(node.name, "class", f"class:{node.name}:{dump}")
        )
        return

    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        targets = [node.target]

    for target in targets:
        for tname in _extract_target_names(target):
            category = "dunder_all" if tname == "__all__" else "var"
            bound_names.setdefault(tname, []).append(
                _BoundNameEntry(tname, category, f"{category}:{tname}:{dump}")
            )


def _detect_shared_line_statements(body: list[ast.stmt]) -> str | None:
    """Return conflict detail if any two top-level statements share a physical line."""
    spans = [(*_node_span(node), type(node).__name__) for node in body]
    spans.sort(key=lambda item: (item[0], item[1]))
    for idx in range(1, len(spans)):
        prev_start, prev_end, prev_kind = spans[idx - 1]
        cur_start, cur_end, cur_kind = spans[idx]
        if prev_end >= cur_start:
            return (
                f"{prev_kind}@L{prev_start}-L{prev_end}"
                f"_overlaps_{cur_kind}@L{cur_start}-L{cur_end}"
            )
    return None


def _parse_module(label: str, source: str, file_path: str) -> tuple[_ParsedModule | None, str | None]:
    try:
        tree = ast.parse(source, filename=file_path)
    except (SyntaxError, ValueError) as exc:
        return None, f"syntax_error:{label}:{exc}"

    lines = source.splitlines()
    docstring_slice: str | None = None
    future_imports: list[_ImportItem] = []
    imports: list[_ImportItem] = []
    seen_def = False

    dunder_all_count = 0
    dunder_all_info = _DunderAllInfo(
        present=False,
        is_literal=True,
        entries=(),
        container="list",
        position="after_defs",
        raw_dump="",
        raw_source="",
    )

    defs: dict[str, _DefRecord] = {}
    def_order: list[str] = []
    duplicate_defs: list[str] = []

    vars_map: dict[str, _VarStmt] = {}
    var_order: list[str] = []
    all_var_stmts: list[_VarStmt] = []
    duplicate_vars: list[str] = []

    other_stmts: list[tuple[ast.stmt, str, str]] = []
    body_items: list[_BodyItem] = []
    bound_names: dict[str, list[_BoundNameEntry]] = {}
    other_dump_counts: dict[str, int] = {}
    var_dump_counts: dict[str, int] = {}

    shared_line_detail = _detect_shared_line_statements(tree.body)

    for idx, node in enumerate(tree.body):
        if _is_module_docstring(idx, node):
            docstring_slice = _slice_node(lines, node)
            continue

        node_dump = ast.dump(node, include_attributes=False)
        _record_bound_names(bound_names, node, node_dump)

        if isinstance(node, ast.Import):
            for alias in node.names:
                item = _ImportItem("import", 0, alias.name, alias.name, alias.asname)
                if item not in imports:
                    imports.append(item)
            continue

        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                item = _ImportItem("from", node.level, mod, alias.name, alias.asname)
                target_list = future_imports if item.is_future else imports
                if item not in target_list:
                    target_list.append(item)
            continue

        all_val = _is_dunder_all_stmt(node)
        if all_val is not None:
            dunder_all_count += 1
            raw_source = _slice_node(lines, node)
            pos = "after_defs" if seen_def else "before_defs"
            is_lit = (
                dunder_all_count == 1
                and isinstance(all_val, (ast.List, ast.Tuple))
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in all_val.elts)
            )
            if is_lit:
                assert isinstance(all_val, (ast.List, ast.Tuple))
                entries = tuple(e.value for e in all_val.elts)  # type: ignore[union-attr]
                container = "tuple" if isinstance(all_val, ast.Tuple) else "list"
                dunder_all_info = _DunderAllInfo(True, True, entries, container, pos, node_dump, raw_source)
            else:
                dunder_all_info = _DunderAllInfo(True, False, (), "list", pos, node_dump, raw_source)
            if dunder_all_count == 1:
                body_items.append(_BodyItem("dunder_all", "dunder_all", raw_source, node_dump, node))
            continue

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            seen_def = True
            name = node.name
            src_slice = _slice_node(lines, node)
            if name in defs:
                duplicate_defs.append(name)
            else:
                defs[name] = _DefRecord(name, node, src_slice, node_dump)
                def_order.append(name)
                body_items.append(_BodyItem(f"def:{name}", "def", src_slice, node_dump, node))
            continue

        var_name = _is_single_name_var(node)
        if var_name is not None:
            src_slice = _slice_node(lines, node)
            stmt_rec = _VarStmt(var_name, node, src_slice, node_dump)
            all_var_stmts.append(stmt_rec)
            occ = var_dump_counts.get(node_dump, 0)
            var_dump_counts[node_dump] = occ + 1
            if var_name in vars_map:
                duplicate_vars.append(var_name)
                body_items.append(
                    _BodyItem(f"var_dup:{var_name}:{occ}:{node_dump}", "var", src_slice, node_dump, node)
                )
            else:
                vars_map[var_name] = stmt_rec
                var_order.append(var_name)
                body_items.append(_BodyItem(f"var:{var_name}", "var", src_slice, node_dump, node))
            continue

        src_slice = _slice_node(lines, node)
        other_stmts.append((node, src_slice, node_dump))
        occ = other_dump_counts.get(node_dump, 0)
        other_dump_counts[node_dump] = occ + 1
        body_items.append(_BodyItem(f"other:{occ}:{node_dump}", "other", src_slice, node_dump, node))

    return (
        _ParsedModule(
            label=label,
            source=source,
            lines=lines,
            tree=tree,
            docstring_slice=docstring_slice,
            future_imports=future_imports,
            imports=imports,
            dunder_all=dunder_all_info,
            dunder_all_count=dunder_all_count,
            defs=defs,
            def_order=def_order,
            duplicate_defs=duplicate_defs,
            vars=vars_map,
            var_order=var_order,
            all_var_stmts=all_var_stmts,
            duplicate_vars=duplicate_vars,
            other_stmts=other_stmts,
            body_items=body_items,
            bound_names=bound_names,
            shared_line_detail=shared_line_detail,
        ),
        None,
    )
