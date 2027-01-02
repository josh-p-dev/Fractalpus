#!/usr/bin/env python3
"""Fast (<2s) AST-based live-reachability hard-gate for ``fractalpus/``.

Pure Python 3.10+ standard library, ``python -I`` / ``PYTHONPATH=""`` safe.
"""

from __future__ import annotations

import argparse
import ast
import collections
import concurrent.futures
import datetime
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

CACHE_SCHEMA_VERSION = 1
CACHE_REL_PATH = (".ops", "cache", "reachability_graph_v1.json")

SKIP_DIRS = frozenset(
    {
        ".git",
        ".worktrees",
        "__pycache__",
        ".ops",
        "dist",
        "build",
        "node_modules",
        "target",
    }
)

WIRING_EXEMPT_TOKEN = "# wiring-exempt"
SPECIAL_ENTRYPOINT_FILES = ("scripts/fractalpus_mcp_server.py",)
_FAST_LINE_RE = re.compile(
    r"^[ \t]*(?:from |import |COMMAND_SPEC\b|BUS_COMMAND_SPECS?\b|BACKWARD_COMPAT_EXPORTS\b|ORGAN_PROBE_SPEC\b|ORGAN_META\b|MCP_TOOLS\b|def (?:register_parser|passthrough_dispatch|register_subparser|handle)\b|@[^\n]*(?:\.tool\b|register_organ_probe\b|register_bus_command\b))",
    re.MULTILINE,
)
_DYN_IMPORT_RE = re.compile(r"""import_module\(\s*["']([^"']+)["']""")
_RESOLVE_SYM_RE = re.compile(r"""resolve_symbol\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""")
_BUS_ATTR_REF_RE = re.compile(
    r"""\b(?:ob|org_bus|bus_cells_mod|_BUS_CELLS_MOD|_bus_cells)\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)"""
)
_SKIP_BUS_CELL_SYMBOLS = frozenset(
    {"__all__", "__doc__", "__name__", "__package__", "__file__", "__spec__"}
)


def _normalize_rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _module_name_from_rel(rel_path: str) -> str | None:
    norm = _normalize_rel(rel_path)
    if not norm.endswith(".py"):
        return None
    if norm.startswith("fractalpus/"):
        parts = norm[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if not parts:
            return None
        return ".".join(parts)
    if norm == "scripts/fractalpus_mcp_server.py":
        return "scripts.fractalpus_mcp_server"
    return None


def _is_package_init(rel_path: str) -> bool:
    return _normalize_rel(rel_path).endswith("/__init__.py")


def _discover_python_files(repo_root: Path) -> list[tuple[str, Path, int, int]]:
    results: list[tuple[str, Path, int, int]] = []
    pkg_dir = repo_root / "fractalpus"
    if pkg_dir.is_dir():
        stack: list[tuple[str, str]] = [(str(pkg_dir), "fractalpus")]
        while stack:
            dir_str, rel_prefix = stack.pop()
            try:
                with os.scandir(dir_str) as it:
                    for entry in it:
                        name = entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if name not in SKIP_DIRS:
                                    stack.append((entry.path, f"{rel_prefix}/{name}"))
                            elif name.endswith(".py") and entry.is_file(follow_symlinks=False):
                                st = entry.stat(follow_symlinks=False)
                                results.append((f"{rel_prefix}/{name}", Path(entry.path), st.st_size, st.st_mtime_ns))
                        except OSError:
                            continue
            except OSError:
                continue
    for special in SPECIAL_ENTRYPOINT_FILES:
        special_path = repo_root / special
        try:
            st = special_path.stat(follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                results.append((special, special_path, st.st_size, st.st_mtime_ns))
        except OSError:
            continue
    return results


def _resolve_relative_base(module_name: str, is_pkg_init: bool, level: int, mod: str | None) -> str | None:
    if level <= 0:
        return mod
    parts = module_name.split(".")
    pkg_parts = parts if is_pkg_init else parts[:-1]
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
    if mod:
        base_parts = [*base_parts, *mod.split(".")]
    if not base_parts:
        return None
    return ".".join(base_parts)


def _extract_bus_cell_defs(source: str) -> list[str]:
    """Return top-level symbol definitions exported by a ``fractalpus/bus_cells/`` module."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for node in tree.body:
        cand: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            cand.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    cand.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            cand.append(node.target.id)
        for nm in cand:
            if nm and nm not in _SKIP_BUS_CELL_SYMBOLS and nm not in seen:
                seen.add(nm)
                names.append(nm)
    return names


def _is_direct_non_private_py(rel: str, prefix: str) -> bool:
    norm = _normalize_rel(rel)
    if not norm.startswith(prefix):
        return False
    tail = norm[len(prefix) :]
    if "/" in tail or not tail.endswith(".py"):
        return False
    return not tail.startswith("_")


def _extract_file_facts(
    rel: str,
    full_path: Path,
    mod_name: str,
    is_pkg_init: bool,
    source: str | None = None,
) -> tuple[
    str,
    str,
    bool,
    list[str],
    list[tuple[int, str | None, list[str]]],
    list[str],
    list[str],
    list[str],
    list[str],
] | None:
    """Extract AST-verified imports, entrypoint flags, and dynamic registry contracts."""
    if source is None:
        try:
            source = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None

    has_cmd_spec = False
    has_mcp = False
    has_bus_cmd_spec = False
    has_cli_cell_contract = False
    has_organ_probe_contract = False
    has_organ_meta = False
    has_handle_fn = False
    has_bus_cell_subparser = False
    imports_abs: list[str] = []
    imports_from: list[tuple[int, str | None, list[str]]] = []
    dynamic_imports: list[str] = []
    symbol_refs: list[str] = []
    reg_markers: list[str] = []
    bus_cell_defs: list[str] = []

    if (
        "import " in source
        or "COMMAND_SPEC" in source
        or "BACKWARD_COMPAT_EXPORTS" in source
        or "ORGAN_PROBE_SPEC" in source
        or "register_organ_probe" in source
        or "register_bus_command" in source
        or "ORGAN_META" in source
        or "def register_parser" in source
        or "def passthrough_dispatch" in source
        or "def register_subparser" in source
        or "def handle" in source
        or "MCP_TOOLS" in source
        or "register_tool(" in source
        or ".tool" in source
    ):
        # Fast path: jump directly to import/marker lines via compiled regex.
        snippets: list[str] = []
        src_len = len(source)
        for m in _FAST_LINE_RE.finditer(source):
            start = m.start()
            end = source.find("\n", start)
            if end == -1:
                end = src_len
            stripped = source[start:end].lstrip()
            if stripped.startswith("from ") and " import " in stripped:
                stmt = stripped
                paren_balance = stmt.count("(") - stmt.count(")")
                pos = end
                while paren_balance > 0 and pos < src_len:
                    nxt_end = source.find("\n", pos + 1)
                    if nxt_end == -1:
                        nxt_end = src_len
                    nxt = source[pos + 1 : nxt_end]
                    stmt += "\n" + nxt
                    paren_balance += nxt.count("(") - nxt.count(")")
                    pos = nxt_end
                while stmt.rstrip().endswith("\\") and pos < src_len:
                    nxt_end = source.find("\n", pos + 1)
                    if nxt_end == -1:
                        nxt_end = src_len
                    stmt = stmt.rstrip()[:-1] + " " + source[pos + 1 : nxt_end].strip()
                    pos = nxt_end
                head, _, tail = stmt.partition(" import ")
                raw_mod = head[5:].strip()
                level = len(raw_mod) - len(raw_mod.lstrip("."))
                mod = raw_mod[level:] or None
                tail_clean = tail.split("#", 1)[0].strip().strip("()")
                names = [
                    part.strip().split(" as ", 1)[0].strip()
                    for part in tail_clean.replace("\n", " ").split(",")
                ]
                names = [nm for nm in names if nm and (nm.isidentifier() or nm == "*")]
                if mod is None or all(p.isidentifier() for p in mod.split(".")):
                    imports_from.append((level, mod, names))
                else:
                    snippets.append(stmt)
            elif stripped.startswith("import "):
                tail = stripped[7:].split("#", 1)[0].strip()
                if "(" not in tail and "\\" not in tail:
                    for part in tail.split(","):
                        nm = part.strip().split(" as ", 1)[0].strip()
                        if nm:
                            imports_abs.append(nm)
                else:
                    snippets.append(stripped)
            elif stripped.startswith("COMMAND_SPEC") and ("=" in stripped or ":" in stripped):
                has_cmd_spec = True
            elif stripped.startswith(("BUS_COMMAND_SPEC", "BUS_COMMAND_SPECS")) and (
                "=" in stripped or ":" in stripped
            ):
                has_bus_cmd_spec = True
            elif stripped.startswith("BACKWARD_COMPAT_EXPORTS") and ("=" in stripped or ":" in stripped):
                has_cli_cell_contract = True
            elif stripped.startswith("ORGAN_PROBE_SPEC") and ("=" in stripped or ":" in stripped):
                has_organ_probe_contract = True
            elif stripped.startswith("ORGAN_META") and ("=" in stripped or ":" in stripped):
                has_organ_meta = True
            elif stripped.startswith(("def register_parser(", "def passthrough_dispatch(")):
                has_cli_cell_contract = True
            elif stripped.startswith("def register_subparser("):
                has_bus_cell_subparser = True
            elif stripped.startswith("def handle("):
                has_handle_fn = True
            elif stripped.startswith("@") and "register_organ_probe" in stripped:
                has_organ_probe_contract = True
            elif stripped.startswith("@") and "register_bus_command" in stripped:
                has_bus_cmd_spec = True
            elif (stripped.startswith("MCP_TOOLS") and "=" in stripped) or (
                stripped.startswith("@") and ".tool" in stripped
            ):
                has_mcp = True

        if "register_tool(" in source:
            has_mcp = True
        if "import_module(" in source:
            for dm in _DYN_IMPORT_RE.finditer(source):
                dynamic_imports.append(dm.group(1))

        if snippets:
            snippet_src = "\n".join(snippets)
            try:
                tree = ast.parse(snippet_src, filename=rel)
                for node in tree.body:
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imports_abs.append(alias.name)
                    elif isinstance(node, ast.ImportFrom):
                        imports_from.append(
                            (node.level, node.module, [a.name for a in node.names])
                        )
            except SyntaxError:
                pass

    if "resolve_symbol(" in source or "ob." in source or "org_bus." in source or "bus_cells_mod." in source or "_BUS_CELLS_MOD." in source or "_bus_cells." in source:
        seen_sym: set[str] = set()
        for sm in _RESOLVE_SYM_RE.finditer(source):
            sym = sm.group(1)
            if sym not in seen_sym:
                seen_sym.add(sym)
                symbol_refs.append(sym)
        for bm in _BUS_ATTR_REF_RE.finditer(source):
            sym = bm.group(1)
            if sym not in seen_sym:
                seen_sym.add(sym)
                symbol_refs.append(sym)

    if has_bus_cmd_spec and _is_direct_non_private_py(rel, "fractalpus/bus/"):
        reg_markers.append("bus_cmd_spec")
    if has_cli_cell_contract and _is_direct_non_private_py(rel, "fractalpus/commands/cli_cells/"):
        reg_markers.append("cli_cell")
    if has_organ_probe_contract and _is_direct_non_private_py(rel, "fractalpus/organ_probes/"):
        reg_markers.append("organ_probe")
    if has_organ_meta and has_handle_fn and _is_direct_non_private_py(rel, "fractalpus/mcp_server/gen3_organs/"):
        reg_markers.append("gen3_organ")
    if _is_direct_non_private_py(rel, "fractalpus/bus_cells/"):
        if has_bus_cell_subparser:
            reg_markers.append("bus_cell_subparser")
        bus_cell_defs = _extract_bus_cell_defs(source)

    is_ep = _is_entrypoint_fast(rel, has_cmd_spec=has_cmd_spec, has_mcp=has_mcp)
    return (
        rel,
        mod_name,
        is_ep,
        imports_abs,
        imports_from,
        dynamic_imports,
        reg_markers,
        bus_cell_defs,
        symbol_refs,
    )


def _is_entrypoint_fast(rel_path: str, *, has_cmd_spec: bool, has_mcp: bool) -> bool:
    norm = _normalize_rel(rel_path)
    if norm in ("fractalpus/cli.py", "fractalpus/__main__.py", "scripts/fractalpus_mcp_server.py"):
        return True
    if norm.startswith("fractalpus/commands/") and (norm.endswith("_cmd.py") or has_cmd_spec):
        return True
    base = norm.rsplit("/", 1)[-1]
    if norm.startswith("fractalpus/mcp/") or (
        norm.count("/") == 1 and base.startswith("mcp") and base.endswith(".py")
    ):
        return True
    if (
        norm == "fractalpus/bus/heartbeat_supervisor.py"
        or (norm.startswith("fractalpus/bus/autopilot") and base.endswith(".py"))
        or (norm.count("/") == 1 and base.startswith(("autopilot", "daemon")) and base.endswith(".py"))
    ):
        return True
    return has_mcp


def _cache_path(repo_root: Path) -> Path:
    return repo_root.joinpath(*CACHE_REL_PATH)


def _load_facts_cache(cache_file: Path) -> dict[str, list[Any]]:
    try:
        raw = cache_file.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("schema_version") != CACHE_SCHEMA_VERSION:
        return {}
    files = data.get("files")
    if not isinstance(files, dict):
        return {}
    return files


def _save_facts_cache(cache_file: Path, files_map: dict[str, list[Any]]) -> None:
    payload = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "files": files_map,
    }
    tmp_path: str | None = None
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cache_file.parent),
            prefix=".reachability_graph_v1.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp_path, str(cache_file))
        tmp_path = None
    except OSError:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _build_graph(
    repo_root: Path,
    *,
    use_cache: bool = True,
) -> tuple[dict[str, str], dict[str, set[str]], set[str], dict[str, int]]:
    """Return (mod_to_rel, adjacency, entrypoints, dynamic_registry_breakdown)."""
    files = _discover_python_files(repo_root)
    cache_file = _cache_path(repo_root)
    cached_files = _load_facts_cache(cache_file) if use_cache else {}

    work_items: list[tuple[str, Path, str, bool, int, int]] = []
    next_cache: dict[str, list[Any]] = {}
    mod_to_rel: dict[str, str] = {}
    extracted: list[
        tuple[
            str,
            str,
            bool,
            list[str],
            list[tuple[int, str | None, list[str]]],
            list[str],
            list[str],
            list[str],
            list[str],
        ]
    ] = []
    dirty = False

    seen_rels: set[str] = set()
    for rel, full_path, st_size, st_mtime_ns in files:
        mod_name = _module_name_from_rel(rel)
        if not mod_name:
            continue
        seen_rels.add(rel)
        entry = cached_files.get(rel) if use_cache else None
        if (
            isinstance(entry, list)
            and len(entry) == 10
            and entry[0] == st_size
            and entry[1] == st_mtime_ns
            and entry[2] == mod_name
        ):
            _, _, c_mod, c_is_ep, c_abs, c_from, c_dyn, c_markers, c_bc_defs, c_sym_refs = entry
            extracted.append(
                (
                    rel,
                    str(c_mod),
                    bool(c_is_ep),
                    list(c_abs),
                    [(int(lvl), mod, list(names)) for lvl, mod, names in c_from],
                    list(c_dyn),
                    list(c_markers),
                    list(c_bc_defs),
                    list(c_sym_refs),
                )
            )
            mod_to_rel[str(c_mod)] = rel
            next_cache[rel] = entry
        else:
            dirty = True
            work_items.append((rel, full_path, mod_name, _is_package_init(rel), st_size, st_mtime_ns))

    if use_cache and len(cached_files) != len(seen_rels) - len(work_items):
        # Deleted files existed in cache and must be pruned.
        dirty = True

    if work_items:
        def _read_one(path: Path) -> str | None:
            try:
                return path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return None

        with concurrent.futures.ThreadPoolExecutor() as pool:
            sources = list(pool.map(_read_one, (w[1] for w in work_items)))

        for (rel, full_path, mod_name, is_pkg_init, st_size, st_mtime_ns), src in zip(work_items, sources):
            if src is None:
                continue
            item = _extract_file_facts(rel, full_path, mod_name, is_pkg_init, source=src)
            if item is not None:
                extracted.append(item)
                mod_to_rel[item[1]] = item[0]
                next_cache[rel] = [
                    st_size,
                    st_mtime_ns,
                    item[1],
                    item[2],
                    item[3],
                    [[lvl, mod, names] for lvl, mod, names in item[4]],
                    item[5],
                    item[6],
                    item[7],
                    item[8],
                ]

    if use_cache and (dirty or not cache_file.is_file()):
        _save_facts_cache(cache_file, next_cache)

    all_modules = set(mod_to_rel.keys())
    adjacency: dict[str, set[str]] = {m: set() for m in all_modules}
    entrypoints: set[str] = set()
    bus_cell_symbol_index: dict[str, str] = {}
    dynamic_breakdown: dict[str, int] = {
        "bus_cmd_spec": 0,
        "cli_cell": 0,
        "organ_probe": 0,
        "gen3_organ": 0,
        "bus_cell_subparser": 0,
        "bus_cell_symbol_ref": 0,
    }

    # Build deterministic symbol -> bus_cell module index (mirrors bus_cells/__init__.py)
    for _rel, mod_name, _is_ep, _abs, _from, _dyn, _markers, bc_defs, _sym_refs in sorted(
        extracted, key=lambda x: x[1]
    ):
        for sym in bc_defs:
            bus_cell_symbol_index.setdefault(sym, mod_name)

    def _add_dyn_edge(parent_mod: str, child_mod: str, kind: str) -> None:
        if (
            parent_mod in all_modules
            and child_mod in all_modules
            and child_mod not in adjacency[parent_mod]
        ):
            adjacency[parent_mod].add(child_mod)
            dynamic_breakdown[kind] = dynamic_breakdown.get(kind, 0) + 1

    for rel, mod_name, is_ep, imports_abs, imports_from, dynamic_imports, reg_markers, _bc_defs, symbol_refs in extracted:
        if is_ep:
            entrypoints.add(mod_name)
        deps = adjacency[mod_name]
        is_pkg_init = _is_package_init(rel)
        for name in imports_abs:
            if name in all_modules:
                deps.add(name)
            if "." in name:
                parent = name.rsplit(".", 1)[0]
                if parent in all_modules:
                    deps.add(parent)
        for level, mod, names in imports_from:
            base = _resolve_relative_base(mod_name, is_pkg_init, level, mod)
            if base:
                if base in all_modules:
                    deps.add(base)
                for alias_name in names:
                    if alias_name == "*":
                        continue
                    candidate = f"{base}.{alias_name}"
                    if candidate in all_modules:
                        deps.add(candidate)
        for lit in dynamic_imports:
            if lit in all_modules:
                deps.add(lit)

        for marker in reg_markers:
            if marker == "bus_cmd_spec":
                _add_dyn_edge("fractalpus.bus", mod_name, "bus_cmd_spec")
            elif marker == "cli_cell":
                _add_dyn_edge("fractalpus.commands.cli_cells", mod_name, "cli_cell")
            elif marker == "organ_probe":
                _add_dyn_edge("fractalpus.organ_probes", mod_name, "organ_probe")
            elif marker == "gen3_organ":
                if "fractalpus.mcp_server.discovery" in all_modules:
                    _add_dyn_edge("fractalpus.mcp_server.discovery", mod_name, "gen3_organ")
                elif "fractalpus.mcp_server.gen3_organs" in all_modules:
                    _add_dyn_edge("fractalpus.mcp_server.gen3_organs", mod_name, "gen3_organ")
            elif marker == "bus_cell_subparser":
                _add_dyn_edge("fractalpus.bus_cells", mod_name, "bus_cell_subparser")

        for sym in symbol_refs:
            target_mod = bus_cell_symbol_index.get(sym)
            if target_mod and target_mod != mod_name:
                _add_dyn_edge(mod_name, target_mod, "bus_cell_symbol_ref")

    return mod_to_rel, adjacency, entrypoints, dynamic_breakdown


def _compute_reachable(adjacency: dict[str, set[str]], entrypoints: set[str]) -> set[str]:
    visited: set[str] = set()
    queue: collections.deque[str] = collections.deque(entrypoints)
    while queue:
        node = queue.popleft()
        if node in visited:
            continue
        visited.add(node)
        for nxt in adjacency.get(node, ()):
            if nxt not in visited:
                queue.append(nxt)
    return visited


def _git_changed_files_and_exemptions(repo_root: Path, base_ref: str) -> tuple[list[str], list[str]]:
    changed_files: list[str] = []
    exempt_hits: list[str] = []

    # Added/modified files relative to base_ref (including untracked? check diff --name-only)
    proc_names = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=AMR", base_ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc_names.returncode == 0:
        for line in proc_names.stdout.splitlines():
            norm = _normalize_rel(line.strip())
            if norm:
                changed_files.append(norm)

    proc_diff = subprocess.run(
        ["git", "diff", "--unified=0", base_ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc_diff.returncode == 0:
        current_file = ""
        for line in proc_diff.stdout.splitlines():
            if line.startswith("+++ b/"):
                current_file = _normalize_rel(line[6:].strip())
            elif line.startswith("+") and not line.startswith("+++") and WIRING_EXEMPT_TOKEN in line:
                exempt_hits.append(current_file or "<unknown>")

    return sorted(set(changed_files)), sorted(set(exempt_hits))


def _scan_files_for_exemptions(repo_root: Path, rel_paths: list[str]) -> list[str]:
    hits: list[str] = []
    for rel in rel_paths:
        norm = _normalize_rel(rel)
        full_path = repo_root / norm
        if not full_path.is_file() or not norm.endswith(".py"):
            continue
        try:
            text = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if WIRING_EXEMPT_TOKEN in text:
            hits.append(norm)
    return sorted(set(hits))


def run_reachability_gate(
    repo_root: Path | None = None,
    *,
    base: str | None = None,
    changed_files: list[str] | None = None,
    full_repo: bool = False,
    strict: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    root = (repo_root or Path.cwd()).resolve()

    mod_to_rel, adjacency, entrypoints, dynamic_breakdown = _build_graph(root, use_cache=use_cache)
    reachable = _compute_reachable(adjacency, entrypoints)

    # Track only fractalpus/ modules in unreachable/total stats
    fractalpus_mods = {m: r for m, r in mod_to_rel.items() if r.startswith("fractalpus/")}
    unreachable_modules = sorted(
        r for m, r in fractalpus_mods.items() if m not in reachable
    )

    is_diff_mode = bool(base) or (changed_files is not None and not full_repo)
    mode = "diff" if is_diff_mode else "full-repo"

    unwired_new_modules: list[str] = []
    new_wiring_exempt_violations: list[str] = []

    if is_diff_mode:
        target_files: list[str] = []
        if base:
            git_files, git_exempts = _git_changed_files_and_exemptions(root, base)
            target_files.extend(git_files)
            new_wiring_exempt_violations.extend(git_exempts)
        if changed_files:
            norm_changed = [_normalize_rel(p) for p in changed_files]
            target_files.extend(norm_changed)
            new_wiring_exempt_violations.extend(_scan_files_for_exemptions(root, norm_changed))

        seen_files = sorted(set(target_files))
        new_wiring_exempt_violations = sorted(set(new_wiring_exempt_violations))
        for rel in seen_files:
            if not rel.startswith("fractalpus/") or not rel.endswith(".py"):
                continue
            mod_name = _module_name_from_rel(rel)
            if mod_name and mod_name in fractalpus_mods and mod_name not in reachable:
                unwired_new_modules.append(rel)

    violations: list[dict[str, str]] = []
    for rel in unwired_new_modules:
        violations.append(
            {
                "kind": "unwired_module",
                "path": rel,
                "message": f"Module '{rel}' has no live caller from CLI/MCP/Autopilot entrypoints.",
            }
        )
    for rel in new_wiring_exempt_violations:
        violations.append(
            {
                "kind": "new_wiring_exempt",
                "path": rel,
                "message": f"New '{WIRING_EXEMPT_TOKEN}' marker added in '{rel}'.",
            }
        )
    if mode == "full-repo" and strict:
        for rel in unreachable_modules:
            violations.append(
                {
                    "kind": "unreachable_module",
                    "path": rel,
                    "message": f"Module '{rel}' is unreachable from live entrypoints.",
                }
            )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ok = len(violations) == 0

    return {
        "ok": ok,
        "mode": mode,
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "elapsed_ms": elapsed_ms,
        "entrypoints_count": len(entrypoints),
        "dynamic_registry_edges": sum(dynamic_breakdown.values()),
        "dynamic_registry_breakdown": dynamic_breakdown,
        "total_modules": len(fractalpus_mods),
        "reachable_count": sum(1 for m in fractalpus_mods if m in reachable),
        "unreachable_count": len(unreachable_modules),
        "unreachable_modules": unreachable_modules,
        "unwired_new_modules": unwired_new_modules,
        "new_wiring_exempt_violations": new_wiring_exempt_violations,
        "violations": violations,
    }


def _format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Reachability Gate ({report['mode']}): {'PASS' if report['ok'] else 'FAIL'}",
        f"  elapsed_ms: {report['elapsed_ms']}",
        f"  entrypoints: {report['entrypoints_count']}",
        f"  modules: {report['reachable_count']}/{report['total_modules']} reachable ({report['unreachable_count']} unreachable)",
    ]
    if report["violations"]:
        lines.append("  violations:")
        for v in report["violations"]:
            lines.append(f"    - [{v['kind']}] {v['message']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fast (<2s) AST live-reachability hard-gate for fractalpus/."
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path (default: current directory).",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref for diff-aware mode (e.g. origin/main).",
    )
    parser.add_argument(
        "--changed-files",
        nargs="+",
        default=None,
        help="Explicit list of changed files for diff-aware mode.",
    )
    parser.add_argument(
        "--full-repo",
        action="store_true",
        help="Run in full-repo reporting mode.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail (exit 1) if any unreachable/violating modules exist.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the incremental JSON facts cache.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_reachability_gate(
        repo_root=Path(args.repo_root),
        base=args.base,
        changed_files=args.changed_files,
        full_repo=args.full_repo,
        strict=args.strict,
        use_cache=not args.no_cache,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_text(report))

    if report["mode"] == "diff":
        return 0 if report["ok"] else 1
    if args.strict and not report["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
