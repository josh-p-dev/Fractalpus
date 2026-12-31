"""Structural inventory harvester and evidence packet builder for exorcist."""

from __future__ import annotations

import ast
import os
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .harvester_config import (
    _classify_empty_body,
    _collect_local_imports,
    _context_comment_for_line,
    _extract_dict_literal_flags,
    _harvest_json_numeric_constants,
    _harvest_toml_numeric_constants,
    _has_abstract_decorator,
    _is_abstract_class,
    _is_assert_call_node,
    _is_mock_reference_node,
    _is_numeric_constant,
    _is_silent_except_body,
    _line_snippet,
    _module_name_from_rel_py,
)
from .harvester_docs import (
    _harvest_instruction_docs,
    _iter_repo_files,
)
from .harvester_git import _harvest_git_archaeology
from .models import (
    _CAP_IDENT_TOKENS,
    _CLAMP_FUNC_NAME_RE,
    _JS_CONST_NUM_RE,
    _JS_NOT_IMPL_RE,
    _JS_TS_EXTENSIONS,
    _LOCKFILE_BASENAMES_LOWER,
    _RUST_CONST_NUM_RE,
    _RUST_NOT_IMPL_RE,
    _UPPER_CONST_RE,
    SCHEMA_VERSION,
    EvidencePacket,
    GitArchaeology,
    InstructionDocFact,
    StructuralInventory,
    _facade_attr,
    _is_test_path,
    _utc_now_iso,
    emit_exorcist_decision_effect,
    exorcist_ops_dir_context,
)


def _read_text_no_hash(path: Path, *, max_chars: int) -> str:
    """Read UTF-8 text bounded to max_chars without computing a SHA-256 digest."""
    text = path.read_bytes().decode("utf-8", errors="replace")
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars]
    return text


def _is_self_registering_module(py_tree: ast.Module) -> bool:
    for stmt in py_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in stmt.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                dec_name = ""
                if isinstance(target, ast.Name):
                    dec_name = target.id
                elif isinstance(target, ast.Attribute):
                    dec_name = target.attr
                if dec_name == "register" or dec_name.startswith("register_"):
                    return True
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in {
                "register_subparser",
                "register_parser",
                "register",
            }:
                return True
    return False


def _is_standard_cellular_plugin_path(rel_path: str) -> bool:
    parts = rel_path.split("/")
    fname = parts[-1] if parts else ""
    if any(p in {"bus_cells", "cli_cells", "organ_probes"} for p in parts[:-1]):
        return True
    if len(parts) >= 3 and "hooks" in parts[:-2] and "guards" in parts[:-1]:
        return True
    return len(parts) >= 2 and "commands" in parts[:-1] and fname.endswith("_cmd.py")


def _cap_const_name(expr: ast.AST) -> str | None:
    if isinstance(expr, ast.Name) and _UPPER_CONST_RE.match(expr.id):
        if any(tok in expr.id for tok in _CAP_IDENT_TOKENS):
            return expr.id
    elif (
        isinstance(expr, ast.Attribute)
        and _UPPER_CONST_RE.match(expr.attr)
        and any(tok in expr.attr for tok in _CAP_IDENT_TOKENS)
    ):
        try:
            return ast.unparse(expr)
        except (TypeError, ValueError):
            return expr.attr
    return None


def _find_body_cap_ref(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    for sub in ast.walk(fn_node):
        ref = _cap_const_name(sub)
        if ref is not None:
            return ref
    return ""


def _scan_single_file_facts(
    fpath_str: str, rel: str, max_doc_chars: int
) -> dict[str, Any]:
    """Scan one file and return neutral structural facts (pure, picklable)."""
    fpath = Path(fpath_str)
    suffix = fpath.suffix.lower()
    name_lower = fpath.name.lower()

    not_impl: list[dict[str, Any]] = []
    empty_bodies: list[dict[str, Any]] = []
    silent_excepts: list[dict[str, Any]] = []
    hardcoded_nums: list[dict[str, Any]] = []
    stub_dicts: list[dict[str, Any]] = []
    test_ratios: list[dict[str, Any]] = []
    silent_clamps: list[dict[str, Any]] = []
    unparseable_py: list[dict[str, str]] = []
    prod_mod: tuple[str, str] | None = None
    prod_imports: tuple[str, list[str]] | None = None
    dyn_loader_pkg: str | None = None
    self_reg_rel: str | None = None

    def _result() -> dict[str, Any]:
        return {
            "not_impl": not_impl,
            "empty_bodies": empty_bodies,
            "silent_excepts": silent_excepts,
            "hardcoded_nums": hardcoded_nums,
            "stub_dicts": stub_dicts,
            "test_ratios": test_ratios,
            "silent_clamps": silent_clamps,
            "unparseable_py": unparseable_py,
            "prod_mod": prod_mod,
            "prod_imports": prod_imports,
            "dyn_loader_pkg": dyn_loader_pkg,
            "self_reg_rel": self_reg_rel,
        }

    if suffix == ".json" and name_lower not in _LOCKFILE_BASENAMES_LOWER:
        try:
            text = _read_text_no_hash(fpath, max_chars=max_doc_chars)
        except OSError:
            return _result()
        _harvest_json_numeric_constants(rel, text, hardcoded_nums)
        return _result()

    if suffix == ".toml" and name_lower not in _LOCKFILE_BASENAMES_LOWER:
        try:
            text = _read_text_no_hash(fpath, max_chars=max_doc_chars)
        except OSError:
            return _result()
        _harvest_toml_numeric_constants(rel, text, hardcoded_nums)
        return _result()

    if suffix in _JS_TS_EXTENSIONS:
        try:
            text = _read_text_no_hash(fpath, max_chars=max_doc_chars)
        except OSError:
            return _result()
        lines = text.splitlines()
        for line_no, line in enumerate(lines, start=1):
            c_match = _JS_CONST_NUM_RE.match(line)
            if c_match:
                raw_num = c_match.group(2)
                val: int | float = float(raw_num) if "." in raw_num else int(raw_num)
                hardcoded_nums.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "symbol": c_match.group(1),
                        "value": val,
                        "context_comment": _context_comment_for_line(lines, line_no),
                        "source_kind": "js_ts_const",
                        "snippet": line.strip(),
                    }
                )
            if _JS_NOT_IMPL_RE.search(line):
                not_impl.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "symbol": "<js_ts>",
                        "is_abstract_or_protocol": False,
                        "language": "js_ts",
                        "snippet": line.strip(),
                    }
                )
        return _result()

    if suffix == ".rs":
        try:
            text = _read_text_no_hash(fpath, max_chars=max_doc_chars)
        except OSError:
            return _result()
        lines = text.splitlines()
        for line_no, line in enumerate(lines, start=1):
            r_match = _RUST_CONST_NUM_RE.match(line)
            if r_match:
                raw_num = r_match.group(2)
                val = float(raw_num) if "." in raw_num else int(raw_num)
                hardcoded_nums.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "symbol": r_match.group(1),
                        "value": val,
                        "context_comment": _context_comment_for_line(lines, line_no),
                        "source_kind": "rust_const",
                        "snippet": line.strip(),
                    }
                )
            if _RUST_NOT_IMPL_RE.search(line):
                not_impl.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "symbol": "<rust>",
                        "is_abstract_or_protocol": False,
                        "language": "rust",
                        "snippet": line.strip(),
                    }
                )
        return _result()

    if suffix != ".py":
        return _result()

    try:
        text = fpath.read_bytes().decode("utf-8", errors="replace")
    except OSError as exc:
        unparseable_py.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
        return _result()
    try:
        tree = ast.parse(text, filename=rel)
    except (SyntaxError, ValueError) as exc:
        unparseable_py.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
        return _result()

    lines = text.splitlines()
    is_test = _is_test_path(rel)
    module_name = _module_name_from_rel_py(rel)

    if is_test:
        local_imports = _collect_local_imports(tree, module_name)
        test_count = 0
        assert_count = 0
        mock_count = 0
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and node.name.startswith("test_"):
                test_count += 1
            elif isinstance(node, ast.Assert) or isinstance(node, ast.Call) and _is_assert_call_node(node):
                assert_count += 1
            if _is_mock_reference_node(node):
                mock_count += 1
        ratio = (
            round(mock_count / assert_count, 4)
            if assert_count > 0
            else (float(mock_count) if mock_count > 0 else 0.0)
        )
        test_ratios.append(
            {
                "path": rel,
                "test_count": test_count,
                "assert_count": assert_count,
                "mock_reference_count": mock_count,
                "mock_to_assert_ratio": ratio,
                "imported_modules": local_imports,
            }
        )
        return _result()

    if fpath.stem not in {"__init__", "__main__"} and module_name:
        prod_mod = (module_name, rel)
    pkg_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if _is_self_registering_module(tree):
        self_reg_rel = rel

    local_imports_list: list[str] = []
    local_imports_seen: set[str] = set()
    found_dynamic_loader = False

    def _add_import(name: str) -> None:
        if name and name not in local_imports_seen:
            local_imports_seen.add(name)
            local_imports_list.append(name)

    class _PyVisitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.class_abstract_stack: list[bool] = []
            self.fn_stack: list[str] = []
            self.fn_abstract_stack: list[bool] = []
            self.depth_in_fn = 0

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.class_abstract_stack.append(_is_abstract_class(node))
            self.generic_visit(node)
            self.class_abstract_stack.pop()

        def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            in_abstract_cls = bool(
                self.class_abstract_stack and self.class_abstract_stack[-1]
            )
            is_abs = in_abstract_cls or _has_abstract_decorator(node)
            empty_kind = _classify_empty_body(node.body)
            if empty_kind is not None and not is_abs:
                empty_bodies.append(
                    {
                        "path": rel,
                        "line": node.lineno,
                        "symbol": node.name,
                        "body_kind": empty_kind,
                        "is_abstract_or_protocol": is_abs,
                        "language": "python",
                        "snippet": _line_snippet(lines, node.lineno),
                    }
                )
            if _CLAMP_FUNC_NAME_RE.match(node.name):
                silent_clamps.append(
                    {
                        "path": rel,
                        "line": node.lineno,
                        "symbol": node.name,
                        "pattern_kind": "clamp_function",
                        "cap_reference": _find_body_cap_ref(node),
                        "context_comment": _context_comment_for_line(
                            lines, node.lineno
                        ),
                        "snippet": _line_snippet(lines, node.lineno),
                    }
                )
            self.fn_stack.append(node.name)
            self.fn_abstract_stack.append(is_abs)
            self.depth_in_fn += 1
            self.generic_visit(node)
            self.depth_in_fn -= 1
            self.fn_abstract_stack.pop()
            self.fn_stack.pop()

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                _add_import(alias.name)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.level > 0:
                pkg_parts = module_name.split(".")[:-1]
                up = node.level - 1
                if up > 0:
                    pkg_parts = pkg_parts[:-up] if up <= len(pkg_parts) else []
                base = ".".join(pkg_parts)
                if node.module:
                    full = f"{base}.{node.module}" if base else node.module
                    _add_import(full)
                    for alias in node.names:
                        if alias.name != "*":
                            _add_import(f"{full}.{alias.name}")
                else:
                    for alias in node.names:
                        if alias.name != "*":
                            full = f"{base}.{alias.name}" if base else alias.name
                            _add_import(full)
            elif node.module:
                _add_import(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        _add_import(f"{node.module}.{alias.name}")

        def visit_Call(self, node: ast.Call) -> None:
            nonlocal found_dynamic_loader
            func = node.func
            if not found_dynamic_loader:
                if isinstance(func, ast.Attribute):
                    if func.attr in {
                        "glob",
                        "rglob",
                        "iterdir",
                        "iter_modules",
                        "import_module",
                    }:
                        found_dynamic_loader = True
                elif isinstance(func, ast.Name) and func.id in {
                    "iter_modules",
                    "import_module",
                    "__import__",
                }:
                    found_dynamic_loader = True
            if (
                isinstance(func, ast.Name)
                and func.id == "min"
                and len(node.args) >= 2
            ):
                cap_ref: str | None = None
                has_non_literal = any(
                    _is_numeric_constant(a) is None for a in node.args
                )
                for arg in node.args:
                    ref = _cap_const_name(arg)
                    if ref is not None:
                        cap_ref = ref
                        break
                if cap_ref is None and has_non_literal:
                    for arg in node.args:
                        num = _is_numeric_constant(arg)
                        if isinstance(num, int) and num > 0:
                            cap_ref = str(num)
                            break
                if cap_ref is not None:
                    sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                    silent_clamps.append(
                        {
                            "path": rel,
                            "line": node.lineno,
                            "symbol": sym,
                            "pattern_kind": "min_cap_clamp",
                            "cap_reference": cap_ref,
                            "context_comment": _context_comment_for_line(
                                lines, node.lineno
                            ),
                            "snippet": _line_snippet(lines, node.lineno),
                        }
                    )
            self.generic_visit(node)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_fn(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_fn(node)

        def visit_Raise(self, node: ast.Raise) -> None:
            exc = node.exc
            is_ni = False
            if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
                is_ni = True
            elif isinstance(exc, ast.Call):
                func = exc.func
                if isinstance(func, ast.Name) and func.id == "NotImplementedError" or (
                    isinstance(func, ast.Attribute)
                    and func.attr == "NotImplementedError"
                ):
                    is_ni = True
            if is_ni:
                sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                is_abs = bool(self.fn_abstract_stack and self.fn_abstract_stack[-1])
                not_impl.append(
                    {
                        "path": rel,
                        "line": node.lineno,
                        "symbol": sym,
                        "is_abstract_or_protocol": is_abs,
                        "language": "python",
                        "snippet": _line_snippet(lines, node.lineno),
                    }
                )
            self.generic_visit(node)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            if _is_silent_except_body(node.body):
                exc_type = "bare_except"
                if node.type is not None:
                    try:
                        exc_type = ast.unparse(node.type)
                    except (TypeError, ValueError):
                        exc_type = "Exception"
                sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                silent_excepts.append(
                    {
                        "path": rel,
                        "line": node.lineno,
                        "symbol": sym,
                        "exception_type": exc_type,
                        "snippet": _line_snippet(lines, node.lineno),
                    }
                )
            self.generic_visit(node)

        def visit_Return(self, node: ast.Return) -> None:
            if self.fn_stack and isinstance(node.value, ast.Dict):
                extracted = _extract_dict_literal_flags(node.value)
                if extracted is not None:
                    keys, literal_flags = extracted
                    stub_dicts.append(
                        {
                            "path": rel,
                            "line": node.lineno,
                            "symbol": self.fn_stack[-1],
                            "keys": keys,
                            "literal_flags": literal_flags,
                            "snippet": _line_snippet(lines, node.lineno),
                        }
                    )
            self.generic_visit(node)

        def _record_numeric_target(
            self, target: ast.expr, value: ast.expr | None, line_no: int
        ) -> None:
            if self.depth_in_fn > 0:
                return
            if not isinstance(target, ast.Name):
                return
            num_val = _is_numeric_constant(value)
            if num_val is None:
                return
            sym = target.id
            if not _UPPER_CONST_RE.match(sym) and not self.class_abstract_stack:
                return
            hardcoded_nums.append(
                {
                    "path": rel,
                    "line": line_no,
                    "symbol": sym,
                    "value": num_val,
                    "context_comment": _context_comment_for_line(lines, line_no),
                    "source_kind": "python_ast",
                    "snippet": _line_snippet(lines, line_no),
                }
            )

        def visit_Assign(self, node: ast.Assign) -> None:
            for tgt in node.targets:
                self._record_numeric_target(tgt, node.value, node.lineno)
            self.generic_visit(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            self._record_numeric_target(node.target, node.value, node.lineno)
            self.generic_visit(node)

    _PyVisitor().visit(tree)
    prod_imports = (rel, sorted(local_imports_list))
    if found_dynamic_loader:
        dyn_loader_pkg = pkg_dir
    return _result()


def _scan_file_batch(
    args: tuple[list[tuple[str, str]], int],
) -> list[dict[str, Any]]:
    """Worker entrypoint to scan a batch of files in one process."""
    batch, max_doc_chars = args
    return [_scan_single_file_facts(fpath_str, rel, max_doc_chars) for fpath_str, rel in batch]


def _harvest_structural_inventory(
    files: Sequence[tuple[Path, str]], *, max_doc_chars: int
) -> tuple[StructuralInventory, list[dict[str, str]]]:
    not_impl: list[dict[str, Any]] = []
    empty_bodies: list[dict[str, Any]] = []
    silent_excepts: list[dict[str, Any]] = []
    hardcoded_nums: list[dict[str, Any]] = []
    stub_dicts: list[dict[str, Any]] = []
    test_ratios: list[dict[str, Any]] = []
    silent_clamps: list[dict[str, Any]] = []
    unparseable_py: list[dict[str, str]] = []

    prod_py_modules: dict[str, str] = {}  # module_name -> rel_path
    prod_py_imports: dict[str, list[str]] = {}  # rel_path -> imports
    dynamic_loader_packages: set[str] = set()
    self_registering_modules: set[str] = set()

    items: list[tuple[str, str]] = [(str(fpath), rel) for fpath, rel in files]
    cpu_count = os.cpu_count() or 1
    results: list[dict[str, Any]] = []

    if len(items) >= 256 and cpu_count > 1:
        chunk_size = max(1, (len(items) + cpu_count - 1) // cpu_count)
        batches = [
            (items[i : i + chunk_size], max_doc_chars)
            for i in range(0, len(items), chunk_size)
        ]
        try:
            with ProcessPoolExecutor(max_workers=len(batches)) as executor:
                for batch_res in executor.map(_scan_file_batch, batches):
                    results.extend(batch_res)
        except (OSError, PermissionError):
            results = _scan_file_batch((items, max_doc_chars))
    else:
        results = _scan_file_batch((items, max_doc_chars))

    for res in results:
        not_impl.extend(res["not_impl"])
        empty_bodies.extend(res["empty_bodies"])
        silent_excepts.extend(res["silent_excepts"])
        hardcoded_nums.extend(res["hardcoded_nums"])
        stub_dicts.extend(res["stub_dicts"])
        test_ratios.extend(res["test_ratios"])
        silent_clamps.extend(res["silent_clamps"])
        unparseable_py.extend(res["unparseable_py"])
        if res["prod_mod"] is not None:
            mod_name, rel_path = res["prod_mod"]
            prod_py_modules[mod_name] = rel_path
        if res["prod_imports"] is not None:
            rel_path, imports_list = res["prod_imports"]
            prod_py_imports[rel_path] = imports_list
        if res["dyn_loader_pkg"] is not None:
            dynamic_loader_packages.add(res["dyn_loader_pkg"])
        if res["self_reg_rel"] is not None:
            self_registering_modules.add(res["self_reg_rel"])

    # Neutral local import graph across non-test .py modules (O(total imports))
    exact_or_prefix_importers: dict[str, set[str]] = {}
    stem_importers: dict[str, set[str]] = {}
    for other_rel, other_imports in prod_py_imports.items():
        for imp in other_imports:
            stem_importers.setdefault(imp.rsplit(".", 1)[-1], set()).add(other_rel)
            parts = imp.split(".")
            prefix = parts[0]
            exact_or_prefix_importers.setdefault(prefix, set()).add(other_rel)
            for part in parts[1:]:
                prefix = f"{prefix}.{part}"
                exact_or_prefix_importers.setdefault(prefix, set()).add(other_rel)

    unreferenced: list[dict[str, Any]] = []
    for mod_name, rel_path in sorted(prod_py_modules.items(), key=lambda kv: kv[1]):
        pkg_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
        if (
            pkg_dir in dynamic_loader_packages
            or rel_path in self_registering_modules
            or _is_standard_cellular_plugin_path(rel_path)
        ):
            continue
        stem = mod_name.split(".")[-1]
        has_importer = any(
            o != rel_path for o in exact_or_prefix_importers.get(mod_name, ())
        ) or any(o != rel_path for o in stem_importers.get(stem, ()))
        if not has_importer:
            unreferenced.append(
                {
                    "path": rel_path,
                    "module_name": mod_name,
                    "importer_count": 0,
                }
            )

    return StructuralInventory(
        not_implemented_raises=tuple(not_impl),
        empty_bodies=tuple(empty_bodies),
        silent_except_blocks=tuple(silent_excepts),
        hardcoded_numeric_constants=tuple(hardcoded_nums),
        stub_like_return_dicts=tuple(stub_dicts),
        test_file_ratios=tuple(test_ratios),
        unreferenced_modules=tuple(unreferenced),
        silent_clamping_patterns=tuple(silent_clamps),
    ), unparseable_py


def _build_council_review_packets(
    instruction_docs: tuple[InstructionDocFact, ...],
    git_arch: GitArchaeology,
    structural: StructuralInventory,
) -> tuple[dict[str, Any], ...]:
    core_docs = [d for d in instruction_docs if d.doc_kind != "reference_doc"]
    ref_docs = [d for d in instruction_docs if d.doc_kind == "reference_doc"]
    core_units = [u for d in core_docs for u in d.units]
    reference_doc_index = [
        {
            "path": d.path,
            "line_count": d.line_count,
            "byte_size": d.byte_size,
            "top_headings": [
                str(s.get("heading", ""))
                for s in d.sections[:10]
                if str(s.get("heading", "")).strip()
            ],
        }
        for d in ref_docs
    ]
    return (
        {
            "investigator": "rule_archaeologist",
            "focus": (
                "Distinguish real security/safety invariants (Bucket A) from "
                "laundered hedges, unjustified AI caps, and bureaucratic theater (Bucket B)."
            ),
            "instruction_doc_paths": [d.path for d in core_docs],
            "unit_count": len(core_units),
            "units": core_units,
            "reference_doc_count": len(ref_docs),
            "reference_doc_index": reference_doc_index,
        },
        {
            "investigator": "vision_detective",
            "focus": (
                "Compare earliest commits and original README vision against current "
                "state to detect intent erosion and abandoned ambitious paths."
            ),
            "is_git_repo": git_arch.is_git_repo,
            "earliest_commits": list(git_arch.earliest_commits),
            "recent_commits": list(git_arch.recent_commits),
            "readme_diff_excerpt": git_arch.readme_diff_excerpt,
            "abandoned_branches": list(git_arch.abandoned_branches),
        },
        {
            "investigator": "theater_surgeon",
            "focus": (
                "Evaluate neutral structural facts to identify genuine dead shelfware, "
                "unimplemented handlers, silent swallows, and mock-heavy stubs vs. real contracts."
            ),
            "not_implemented_raises": list(structural.not_implemented_raises),
            "empty_bodies": list(structural.empty_bodies),
            "silent_except_blocks": list(structural.silent_except_blocks),
            "stub_like_return_dicts": list(structural.stub_like_return_dicts),
            "silent_clamping_patterns": list(structural.silent_clamping_patterns),
            "todo_comments": list(git_arch.todo_comments),
            "unreferenced_modules": list(structural.unreferenced_modules),
        },
        {
            "investigator": "dual_blade_skeptic",
            "focus": (
                "Challenge both false-positive demon hunts and false-negative security "
                "blind spots across hardcoded numeric limits and test assertion ratios."
            ),
            "hardcoded_numeric_constants": list(
                structural.hardcoded_numeric_constants
            ),
            "silent_clamping_patterns": list(structural.silent_clamping_patterns),
            "test_file_ratios": list(structural.test_file_ratios),
            "instruction_doc_count": len(instruction_docs),
        },
    )


def harvest_repo_evidence(
    repo_root: str | Path,
    *,
    max_doc_chars: int = 200_000,
    max_files: int | None = None,
) -> EvidencePacket:
    """Harvest neutral, line-anchored repository evidence with zero semantic verdicts."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root directory not found: {root}")

    effective_max_files = (
        max(1, int(max_files)) if max_files is not None else None
    )
    effective_max_doc_chars = max(1, int(max_doc_chars))
    files, file_scan_truncated = _iter_repo_files(
        root, max_files=effective_max_files
    )
    with exorcist_ops_dir_context(root / ".ops"):
        docs_fn = _facade_attr("_harvest_instruction_docs", _harvest_instruction_docs)
        git_fn = _facade_attr("_harvest_git_archaeology", _harvest_git_archaeology)
        struct_fn = _facade_attr(
            "_harvest_structural_inventory", _harvest_structural_inventory
        )
        # Overlap I/O-bound docs and git harvesting on worker threads while running
        # structural inventory (which may spawn a ProcessPoolExecutor) on the main
        # thread to avoid POSIX fork-from-thread deadlocks on Linux.
        with ThreadPoolExecutor(max_workers=2) as stage_pool:
            docs_fut = stage_pool.submit(
                docs_fn, files, max_doc_chars=effective_max_doc_chars
            )
            git_fut = stage_pool.submit(
                git_fn, root, files, max_doc_chars=effective_max_doc_chars
            )
            structural, unparseable_py = struct_fn(
                files, max_doc_chars=effective_max_doc_chars
            )
            instruction_docs = docs_fut.result()
            git_arch = git_fut.result()
    council_packets = _facade_attr(
        "_build_council_review_packets", _build_council_review_packets
    )(instruction_docs, git_arch, structural)

    stats = {
        "scanned_file_count": len(files),
        "file_scan_truncated": file_scan_truncated,
        "max_files": effective_max_files,
        "max_doc_chars": effective_max_doc_chars,
        "instruction_doc_count": len(instruction_docs),
        "instruction_unit_count": sum(len(d.units) for d in instruction_docs),
        "truncated_doc_count": sum(1 for d in instruction_docs if d.truncated),
        "earliest_commit_count": len(git_arch.earliest_commits),
        "recent_commit_count": len(git_arch.recent_commits),
        "todo_comment_count": len(git_arch.todo_comments),
        "not_implemented_count": len(structural.not_implemented_raises),
        "empty_body_count": len(structural.empty_bodies),
        "silent_except_count": len(structural.silent_except_blocks),
        "hardcoded_numeric_count": len(structural.hardcoded_numeric_constants),
        "stub_like_return_dict_count": len(structural.stub_like_return_dicts),
        "silent_clamping_count": len(structural.silent_clamping_patterns),
        "test_file_count": len(structural.test_file_ratios),
        "unreferenced_module_count": len(structural.unreferenced_modules),
        "unparseable_py_file_count": len(unparseable_py),
        "unparseable_py_files": unparseable_py,
    }

    packet = EvidencePacket(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        repo_name=root.name,
        harvested_utc=_utc_now_iso(),
        instruction_docs=instruction_docs,
        git_archaeology=git_arch,
        structural_inventory=structural,
        council_review_packets=council_packets,
        stats=stats,
    )
    structural_fact_count = (
        len(structural.not_implemented_raises)
        + len(structural.empty_bodies)
        + len(structural.silent_except_blocks)
        + len(structural.hardcoded_numeric_constants)
        + len(structural.stub_like_return_dicts)
        + len(structural.silent_clamping_patterns)
        + len(structural.unreferenced_modules)
    )
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.harvester_structural",
        action="harvest_repo_evidence",
        consumer_id="exorcist.assessment_consumer",
        activation_mechanism=(
            "fractalpus.exorcist_cells.harvester_structural:harvest_repo_evidence"
        ),
        before=f"repo:{root.name}:evidence=unharvested",
        after=(
            f"repo:{root.name}:docs={len(instruction_docs)},"
            f"structural_facts={structural_fact_count},"
            f"council_packets={len(council_packets)}"
        ),
        receipt_id=f"evidence_packet:{root.name}:{packet.harvested_utc}",
        effective=True,
        ops_dir=root / ".ops",
        detail={
            "scanned_file_count": len(files),
            "instruction_doc_count": len(instruction_docs),
            "structural_fact_count": structural_fact_count,
            "council_packet_count": len(council_packets),
            "is_git_repo": git_arch.is_git_repo,
        },
    )
    return packet
