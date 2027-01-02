"""Layer 1 cell: Rule 1 downstream consumption and Rule 3 live entrypoint test checks."""

from __future__ import annotations

import ast
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from .blood_native_cell import _strip_blood_comments
from .consumption_analysis_cell import (
    _consumed_symbols_for_target,
    _consumer_uses_target,
    _extract_import_alias_map,
)
from .policy_constants_cell import (
    _BLOOD_TEST_FN_RE,
    _EXCLUDED_BLOOD_DIRS,
    _EXCLUDED_PYTHON_DIRS,
    _collect_binding_refs,
    _is_static_exempt_python,
    _is_test_rel_path,
    _iter_files_pruned,
    _module_package,
)


def _has_real_downstream_consumption(mod_id: str, py_graph: dict[str, Any]) -> bool:
    if mod_id in py_graph["entrypoint_roots"] or mod_id in py_graph["registered_cells"]:
        return True
    reachable = py_graph["reachable_from"]
    reverse_consumers = py_graph["reverse_consumers"]
    bindings_by_consumer = py_graph["bindings_by_consumer"]
    consumed_by_consumer = py_graph.get("consumed_by_consumer", {})
    consumed_symbols_by_consumer = py_graph.get("consumed_symbols_by_consumer", {})
    reexports_by_consumer = py_graph.get("reexports_by_consumer", {})
    trees = py_graph["trees"]
    rel_paths = py_graph["rel_paths"]

    # Walk direct consumers and trace multi-hop through explicit re-export facades
    # (literal ``__all__`` or PEP 484 ``sym as sym`` aliases) and package ``__init__.py``.
    queue: deque[tuple[str, set[str] | None]] = deque([(mod_id, None)])
    seen_any: set[str] = {mod_id}
    seen_syms: dict[str, set[str]] = defaultdict(set)
    while queue:
        target, req_syms = queue.popleft()
        for consumer in reverse_consumers.get(target, ()):
            if consumer not in reachable:
                continue
            precomputed = consumed_by_consumer.get(consumer)
            if precomputed is not None:
                if req_syms is None:
                    if target in precomputed:
                        return True
                else:
                    csyms = consumed_symbols_by_consumer.get(consumer, {}).get(target)
                    if csyms and (
                        "*" in csyms
                        or "__dynamic__" in csyms
                        or bool(csyms & req_syms)
                    ):
                        return True
            if precomputed is None or consumer in bindings_by_consumer:
                tree = trees.get(consumer)
                if tree is not None:
                    cons_bindings = bindings_by_consumer.get(consumer, {})
                    if req_syms is None:
                        if _consumer_uses_target(tree, target, cons_bindings):
                            return True
                    else:
                        ln, ac = _collect_binding_refs(tree)
                        cons_aliases = _extract_import_alias_map(
                            tree,
                            package=_module_package(rel_paths.get(consumer, ""), consumer),
                            known_modules=set(rel_paths.keys()),
                        )
                        if _consumed_symbols_for_target(
                            tree,
                            target,
                            cons_bindings,
                            ln,
                            ac,
                            required_symbols=req_syms,
                            import_alias_map=cons_aliases,
                        ):
                            return True
            # Multi-hop re-export facade bridge (strictly scoped to re-exported symbols).
            # Package ``__init__.py`` preserves package-level re-export bridging.
            reexp = reexports_by_consumer.get(consumer, {}).get(target)
            if rel_paths.get(consumer, "").endswith("/__init__.py"):
                if consumer not in seen_any:
                    seen_any.add(consumer)
                    queue.append((consumer, None))
            elif reexp:
                fwd_syms = set(reexp) if req_syms is None else (set(reexp) & req_syms)
                if fwd_syms:
                    new_syms = fwd_syms - seen_syms[consumer]
                    if new_syms:
                        seen_syms[consumer].update(new_syms)
                        queue.append((consumer, new_syms))
    pkg_prefix = f"{mod_id.rsplit('.', 1)[0]}." if "." in mod_id else ""
    if pkg_prefix:
        mod_leaf = mod_id.rsplit(".", 1)[-1]
        sources = py_graph.get("sources", {})
        for sib_id, sib_src in sources.items():
            if (
                sib_id == mod_id
                or not sib_id.startswith(pkg_prefix)
                or sib_id in trees
                or mod_leaf not in sib_src
            ):
                continue
            try:
                sib_tree = ast.parse(sib_src)
            except SyntaxError:
                continue
            imported_names: set[str] = set()
            for node in ast.walk(sib_tree):
                if isinstance(node, ast.ImportFrom) and node.module == mod_id:
                    for alias in node.names:
                        if alias.name != "*":
                            imported_names.add(alias.asname or alias.name)
            if not imported_names:
                continue
            for node in ast.walk(sib_tree):
                if (
                    isinstance(node, ast.Name)
                    and node.id in imported_names
                    and isinstance(node.ctx, ast.Load)
                ):
                    return True
    return False


def _is_nontrivial_assert(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.Constant):
        return False
    # Reject bare `assert mod is not None` when mod is only an imported module name.
    return not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.IsNot)
        and isinstance(test.left, ast.Name)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _test_has_behavioral_assertion(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and _is_nontrivial_assert(node):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if name in {"raises", "assertEqual", "assertIn", "assertNotEqual"}:
                return True
    return False


def _test_invokes_entrypoint_ast(
    tree: ast.Module,
    target_modules: set[str],
    target_paths: set[str],
) -> bool:
    """AST-only check: test must import+call an entrypoint/consumer OR execute it via subprocess/CLI."""
    imported_locals: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in target_modules:
                    imported_locals[alias.asname or alias.name.split(".", 1)[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    if node.module in target_modules:
                        imported_locals["*"] = node.module
                    continue
                full = f"{node.module}.{alias.name}"
                if full in target_modules:
                    imported_locals[alias.asname or alias.name] = full
                elif node.module in target_modules:
                    imported_locals[alias.asname or alias.name] = node.module

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # 1) Direct call to an imported entrypoint/consumer symbol or attribute (`session_start.main(...)`)
        root_name: str | None = None
        cur: ast.AST = func
        while isinstance(cur, ast.Attribute):
            cur = cur.value
        if isinstance(cur, ast.Name):
            root_name = cur.id
        if root_name and root_name in imported_locals:
            return True
        # 2) Subprocess / CLI / dynamic invocation referencing entrypoint path or module in call args
        str_args = [
            sub.value
            for arg in (*node.args, *(kw.value for kw in node.keywords))
            for sub in ast.walk(arg)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
        ]
        if any(
            any(tok in s.replace("\\", "/") for tok in (*target_modules, *target_paths))
            for s in str_args
        ):
            return True
    return False


def _check_python_live_entrypoint_test(
    repo_root: Path,
    mod_id: str,
    entrypoints: list[str],
    consumers: set[str],
    candidate_test_paths: list[str],
) -> bool:
    """RULE 3 + Pillar 6: Verify at least one test invokes a live entrypoint with assertions (AST-only)."""
    target_modules: set[str] = {ep for ep in (*entrypoints, *consumers) if ep != mod_id}
    if mod_id in entrypoints:
        target_modules.add(mod_id)
    target_paths: set[str] = {m.replace(".", "/") + ".py" for m in target_modules}

    for rel in candidate_test_paths:
        full = repo_root / rel
        if not full.is_file():
            continue
        try:
            src = full.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(src, filename=rel)
        except (OSError, SyntaxError):
            continue
        if not _test_has_behavioral_assertion(tree):
            continue
        if _test_invokes_entrypoint_ast(tree, target_modules, target_paths):
            return True
    return False


def _has_real_blood_source(repo_root: Path, rel_dir: str) -> bool:
    if not rel_dir or rel_dir == ".":
        return False
    crate_dir = repo_root / "fractalpus-native" / rel_dir
    if not crate_dir.is_dir() or not (crate_dir / "package.blood").is_file():
        return False
    for bfile in _iter_files_pruned(
        crate_dir, suffix=".blood", excluded_dirs=_EXCLUDED_BLOOD_DIRS
    ):
        if bfile.name == "package.blood":
            continue
        rel = bfile.relative_to(repo_root).as_posix()
        if _is_test_rel_path(rel):
            continue
        try:
            src = bfile.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _strip_blood_comments(src).strip():
            return True
    return False


def _collect_live_python_runtime_sources(
    repo_root: Path, py_graph: dict[str, Any]
) -> list[tuple[str, str]]:
    py_organs: dict[str, str] = py_graph.get("py_organs") or {}
    rel_to_mod: dict[str, str] = {}
    for k, v in py_organs.items():
        if isinstance(v, str) and v.endswith(".py"):
            rel_to_mod[v] = k
        elif isinstance(k, str) and k.endswith(".py") and isinstance(v, str):
            rel_to_mod[k] = v
    reachable_from: dict[str, Any] = py_graph.get("reachable_from") or {}
    cached_sources: dict[str, str] = py_graph.get("sources") or {}

    results: list[tuple[str, str]] = []
    for top in ("fractalpus", "hooks"):
        base_dir = repo_root / top
        if not base_dir.is_dir():
            continue
        for pyfile in _iter_files_pruned(
            base_dir, suffix=".py", excluded_dirs=_EXCLUDED_PYTHON_DIRS
        ):
            rel = pyfile.relative_to(repo_root).as_posix()
            if rel.startswith(("tests/", "scripts/")) or _is_test_rel_path(rel):
                continue
            mod_id = rel_to_mod.get(rel)
            if (
                mod_id is not None
                and _is_static_exempt_python(rel) is None
                and not reachable_from.get(mod_id)
            ):
                continue
            src = cached_sources.get(mod_id, "") if mod_id is not None else ""
            if not src:
                try:
                    src = pyfile.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
            if src:
                results.append((rel, src))
    return results


def _is_cellular_python_wired_blood_crate(
    repo_root: Path,
    rel_dir: str,
    crate_name: str,
    live_py_sources: list[tuple[str, str]],
) -> bool:
    if not _has_real_blood_source(repo_root, rel_dir):
        return False
    tokens = {
        tok
        for tok in (crate_name, rel_dir, rel_dir.rsplit("/", 1)[-1])
        if tok and tok != "."
    }
    if not tokens:
        return False
    pat = re.compile(
        r"(?<![A-Za-z0-9_])(?:"
        + "|".join(re.escape(t) for t in sorted(tokens))
        + r")(?![A-Za-z0-9_])"
    )
    return any(pat.search(src) for _rel, src in live_py_sources)


def _check_blood_live_entrypoint_test(
    repo_root: Path,
    crate_name: str,
    rel_dir: str,
    candidate_blood_tests: list[str],
) -> bool:
    alt_ns = crate_name.replace("_", ".") if crate_name.startswith("fractalpus_") else crate_name
    call_pat = re.compile(
        rf"\b(?:{re.escape(crate_name)}|{re.escape(alt_ns)})\s*\.\s*[A-Za-z_][A-Za-z0-9_]*\s*\("
        rf"|\b(?:route_args|run_cli_args|run_cli)\s*\("
    )
    for rel in candidate_blood_tests:
        full = repo_root / rel
        if not full.is_file():
            continue
        src = _strip_blood_comments(full.read_text(encoding="utf-8", errors="ignore"))
        if not _BLOOD_TEST_FN_RE.search(src):
            continue
        if call_pat.search(src) and (
            crate_name in src
            or alt_ns in src
            or rel.startswith(f"fractalpus-native/{rel_dir}/")
        ):
            return True
    return False
