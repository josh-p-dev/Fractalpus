"""AST-based Subpackage Wiring Coverage probe for Fractalpus.

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads). Dynamically discovers every subpackage under
``<repo_root>/fractalpus/`` and verifies that functional subpackages are
transitively wired into the active runtime loop rather than stranded as
``CLI_ONLY_SHELFWARE`` or ``UNIT_ONLY_UNWIRED``.
"""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import OrganProbeContext, _l3_level_from_shared, _make_level

CORE_PLUMBING_SUBPACKAGES: frozenset[str] = frozenset(
    {"bus", "bus_cells", "commands", "organ_probes", "hooks"}
)

_RUNTIME_GLOB_DIRS: tuple[str, ...] = (
    "hooks",
    "fractalpus/bus",
    "fractalpus/bus_cells",
    "fractalpus/autopilot",
    "fractalpus/evolution",
)

_RUNTIME_EXPLICIT_FILES: tuple[str, ...] = (
    "fractalpus/consolidation/sleep_engine.py",
    "fractalpus/cli.py",
    "fractalpus/cul/ghost_hands.py",
    "fractalpus/cul/choreographer.py",
    "fractalpus/cul/grounding_cascade.py",
)

_CLI_GLOB_DIRS: tuple[str, ...] = (
    "fractalpus/commands",
    "scripts",
)

_TEST_GLOB_DIRS: tuple[str, ...] = ("tests",)

_SCRIPT_LOADER_FUNCS: frozenset[str] = frozenset(
    {
        "load_plugin_script",
        "_load_plugin_script",
        "_load_script_module",
        "_import_sibling_script",
        "_load_sibling_module",
        "load_sibling_module",
    }
)

_MODULE_LOADER_FUNCS: frozenset[str] = frozenset(
    {
        "import_module",
        "find_spec",
        "_module_available",
    }
)


def _discover_subpackages(repo_root: Path) -> list[str]:
    """Dynamically discover all direct child subpackages under ``<repo_root>/fractalpus/``."""
    pkg_dir = repo_root / "fractalpus"
    if not pkg_dir.is_dir():
        return []

    found: list[str] = []
    try:
        entries = sorted(pkg_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        if not entry.is_dir():
            continue
        name = entry.name
        if name == "__pycache__" or name.startswith("_"):
            continue
        has_py = False
        try:
            if (entry / "__init__.py").is_file():
                has_py = True
            else:
                for child in entry.rglob("*.py"):
                    if "__pycache__" not in child.parts:
                        has_py = True
                        break
        except OSError:
            continue
        if has_py:
            found.append(name)
    return found


def _discover_top_level_modules(repo_root: Path) -> list[str]:
    """Dynamically discover all direct child ``*.py`` modules under ``<repo_root>/fractalpus/``."""
    pkg_dir = repo_root / "fractalpus"
    if not pkg_dir.is_dir():
        return []

    found: list[str] = []
    try:
        entries = sorted(pkg_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        if not entry.is_file():
            continue
        if entry.suffix != ".py" or entry.name == "__init__.py":
            continue
        found.append(entry.stem)
    return found


def _discover_scripts(repo_root: Path) -> list[str]:
    """Dynamically discover all direct child ``*.py`` modules under ``<repo_root>/scripts/``."""
    scripts_dir = repo_root / "scripts"
    if not scripts_dir.is_dir():
        return []

    found: list[str] = []
    try:
        entries = sorted(scripts_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        if not entry.is_file():
            continue
        if entry.suffix != ".py" or entry.name == "__init__.py":
            continue
        found.append(entry.stem)
    return found


def _iter_py_files(base_dir: Path) -> list[Path]:
    if not base_dir.is_dir():
        return []
    files: list[Path] = []
    try:
        for path in base_dir.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            if path.is_file():
                files.append(path)
    except OSError:
        return []
    files.sort()
    return files


def _collect_group_files(
    repo_root: Path,
    glob_dirs: tuple[str, ...],
    explicit_files: tuple[str, ...] = (),
) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []

    for rel_dir in glob_dirs:
        for path in _iter_py_files(repo_root / rel_dir):
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                result.append(path)

    for rel_file in explicit_files:
        path = repo_root / rel_file
        if path.is_file():
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                result.append(path)

    result.sort()
    return result


def _rel_posix(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _call_func_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _extract_imported_nodes(
    py_file: Path,
    repo_root: Path,
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str] = frozenset(),
) -> set[str]:
    """Parse ``py_file`` with ``ast`` and return referenced ``pkg:*`` / ``mod:*`` / ``script:*`` nodes."""
    try:
        source = py_file.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(py_file))
    except (OSError, SyntaxError, ValueError):
        return set()

    rel_parts: tuple[str, ...] = ()
    try:
        rel_parts = py_file.resolve().relative_to(repo_root.resolve()).parts
    except ValueError:
        rel_parts = ()

    # Determine the enclosing package parts for relative imports inside fractalpus/
    pkg_parts: list[str] = []
    if len(rel_parts) >= 2 and rel_parts[0] == "fractalpus":
        pkg_parts = list(rel_parts[:-1])
    in_scripts = len(rel_parts) >= 2 and rel_parts[0] == "scripts"

    def _classify_target(name: str) -> str | None:
        if name in discovered_subpkgs:
            return f"pkg:{name}"
        if name in discovered_mods:
            return f"mod:{name}"
        return None

    refs: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name or ""
                if name.startswith("fractalpus."):
                    parts = name.split(".")
                    if len(parts) >= 2:
                        target = _classify_target(parts[1])
                        if target:
                            refs.add(target)
                elif name.startswith("scripts."):
                    parts = name.split(".")
                    if len(parts) >= 2 and parts[1] in discovered_scripts:
                        refs.add(f"script:{parts[1]}")
                elif name and discovered_scripts:
                    first = name.split(".", 1)[0]
                    if first in discovered_scripts:
                        refs.add(f"script:{first}")
        elif isinstance(node, ast.ImportFrom):
            level = int(node.level or 0)
            mod = node.module or ""
            if level == 0:
                if mod == "fractalpus":
                    for alias in node.names:
                        target = _classify_target(alias.name)
                        if target:
                            refs.add(target)
                elif mod.startswith("fractalpus."):
                    parts = mod.split(".")
                    if len(parts) >= 2:
                        target = _classify_target(parts[1])
                        if target:
                            refs.add(target)
                elif mod == "scripts":
                    for alias in node.names:
                        if alias.name in discovered_scripts:
                            refs.add(f"script:{alias.name}")
                elif mod.startswith("scripts."):
                    parts = mod.split(".")
                    if len(parts) >= 2 and parts[1] in discovered_scripts:
                        refs.add(f"script:{parts[1]}")
                elif mod and discovered_scripts:
                    first = mod.split(".", 1)[0]
                    if first in discovered_scripts:
                        refs.add(f"script:{first}")
            elif pkg_parts:
                up = level - 1
                if up == 0:
                    base_parts = list(pkg_parts)
                elif up < len(pkg_parts):
                    base_parts = list(pkg_parts[: len(pkg_parts) - up])
                else:
                    base_parts = []

                if base_parts and base_parts[0] == "fractalpus":
                    if mod:
                        full_parts = base_parts + mod.split(".")
                        if len(full_parts) >= 2:
                            target = _classify_target(full_parts[1])
                            if target:
                                refs.add(target)
                    else:
                        if len(base_parts) == 1:
                            for alias in node.names:
                                target = _classify_target(alias.name)
                                if target:
                                    refs.add(target)
                        elif len(base_parts) >= 2:
                            target = _classify_target(base_parts[1])
                            if target:
                                refs.add(target)
            elif in_scripts and level == 1 and discovered_scripts:
                if mod:
                    first = mod.split(".", 1)[0]
                    if first in discovered_scripts:
                        refs.add(f"script:{first}")
                else:
                    for alias in node.names:
                        if alias.name in discovered_scripts:
                            refs.add(f"script:{alias.name}")
        elif isinstance(node, ast.Call) and node.args:
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                arg_str = first_arg.value.strip()
                if arg_str:
                    func_name = _call_func_name(node)
                    if func_name in _SCRIPT_LOADER_FUNCS:
                        stem = arg_str[8:] if arg_str.startswith("scripts.") else arg_str
                        stem = stem.split(".", 1)[0]
                        if stem in discovered_scripts:
                            refs.add(f"script:{stem}")
                    elif func_name in _MODULE_LOADER_FUNCS:
                        if arg_str.startswith("fractalpus."):
                            parts = arg_str.split(".")
                            if len(parts) >= 2:
                                target = _classify_target(parts[1])
                                if target:
                                    refs.add(target)
                        elif arg_str.startswith("scripts."):
                            parts = arg_str.split(".")
                            if len(parts) >= 2 and parts[1] in discovered_scripts:
                                refs.add(f"script:{parts[1]}")

    return refs


def _extract_imported_subpackages(
    py_file: Path,
    repo_root: Path,
    discovered: frozenset[str],
) -> set[str]:
    """Parse ``py_file`` with ``ast`` and return referenced ``fractalpus.<subpkg>`` names."""
    nodes = _extract_imported_nodes(py_file, repo_root, discovered, frozenset())
    return {node[4:] for node in nodes if node.startswith("pkg:")}


def _subpkg_of_file(py_file: Path, repo_root: Path) -> str | None:
    try:
        rel_parts = py_file.resolve().relative_to(repo_root.resolve()).parts
    except ValueError:
        return None
    if len(rel_parts) >= 3 and rel_parts[0] == "fractalpus":
        return rel_parts[1]
    return None


def _owner_node_of_file(
    py_file: Path,
    repo_root: Path,
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str] = frozenset(),
) -> str | None:
    try:
        rel_parts = py_file.resolve().relative_to(repo_root.resolve()).parts
    except ValueError:
        return None
    if len(rel_parts) >= 3 and rel_parts[0] == "fractalpus":
        if rel_parts[1] in discovered_subpkgs:
            return f"pkg:{rel_parts[1]}"
    elif len(rel_parts) == 2 and rel_parts[0] == "fractalpus":
        filename = rel_parts[1]
        if filename.endswith(".py"):
            stem = Path(filename).stem
            if stem in discovered_mods:
                return f"mod:{stem}"
    elif len(rel_parts) == 2 and rel_parts[0] == "scripts":
        filename = rel_parts[1]
        if filename.endswith(".py"):
            stem = Path(filename).stem
            if stem in discovered_scripts:
                return f"script:{stem}"
    return None


def _node_transitive_label(node: str) -> str:
    if node.startswith("mod:"):
        return f"fractalpus/{node[4:]}.py (transitive)"
    if node.startswith("pkg:"):
        return f"fractalpus/{node[4:]}/ (transitive)"
    if node.startswith("script:"):
        return f"scripts/{node[7:]}.py (transitive)"
    return f"{node} (transitive)"


def audit_subpackage_wiring(repo_root: Path) -> dict[str, Any]:
    """Scan ``repo_root`` with Python ``ast`` and classify every ``fractalpus/<subpkg>``."""
    root = Path(repo_root).resolve()
    discovered_list = _discover_subpackages(root)
    discovered = frozenset(discovered_list)
    discovered_mods_list = _discover_top_level_modules(root)
    discovered_mods = frozenset(discovered_mods_list)
    discovered_scripts_list = _discover_scripts(root)
    discovered_scripts = frozenset(discovered_scripts_list)

    runtime_callers: dict[str, set[str]] = {s: set() for s in discovered_list}
    cli_callers: dict[str, set[str]] = {s: set() for s in discovered_list}
    test_callers: dict[str, set[str]] = {s: set() for s in discovered_list}
    graph_edges: dict[str, set[str]] = {
        **{f"pkg:{s}": set() for s in discovered_list},
        **{f"mod:{m}": set() for m in discovered_mods_list},
        **{f"script:{sc}": set() for sc in discovered_scripts_list},
    }

    # 1. Scan active runtime entrypoints (capturing subpackages, facades, and dynamically loaded scripts)
    runtime_files = _collect_group_files(root, _RUNTIME_GLOB_DIRS, _RUNTIME_EXPLICIT_FILES)
    direct_runtime_nodes: set[str] = set()
    for py_file in runtime_files:
        owner = _owner_node_of_file(py_file, root, discovered, discovered_mods, discovered_scripts)
        rel = _rel_posix(py_file, root)
        for target in _extract_imported_nodes(
            py_file, root, discovered, discovered_mods, discovered_scripts
        ):
            if target == owner:
                continue
            direct_runtime_nodes.add(target)
            if target.startswith("pkg:"):
                runtime_callers[target[4:]].add(rel)

    # 2. Build unified transitive import graph across subpackages, facades, and scripts/*.py
    for subpkg in discovered_list:
        src = f"pkg:{subpkg}"
        for py_file in _iter_py_files(root / "fractalpus" / subpkg):
            for target in _extract_imported_nodes(
                py_file, root, discovered, discovered_mods, discovered_scripts
            ):
                if target != src:
                    graph_edges[src].add(target)

    for mod in discovered_mods_list:
        src = f"mod:{mod}"
        py_file = root / "fractalpus" / f"{mod}.py"
        for target in _extract_imported_nodes(
            py_file, root, discovered, discovered_mods, discovered_scripts
        ):
            if target != src:
                graph_edges[src].add(target)

    for script_stem in discovered_scripts_list:
        src = f"script:{script_stem}"
        py_file = root / "scripts" / f"{script_stem}.py"
        for target in _extract_imported_nodes(
            py_file, root, discovered, discovered_mods, discovered_scripts
        ):
            if target != src:
                graph_edges[src].add(target)

    # 3. Compute transitive reachability from active runtime entrypoints
    reachable_from_runtime_nodes: set[str] = set(direct_runtime_nodes)
    queue: deque[str] = deque(sorted(direct_runtime_nodes))
    while queue:
        curr = queue.popleft()
        for nxt in sorted(graph_edges.get(curr, ())):
            if nxt not in reachable_from_runtime_nodes:
                reachable_from_runtime_nodes.add(nxt)
                queue.append(nxt)
            if nxt.startswith("pkg:"):
                subpkg = nxt[4:]
                if not runtime_callers[subpkg]:
                    runtime_callers[subpkg].add(_node_transitive_label(curr))

    reachable_from_runtime: set[str] = {
        node[4:] for node in reachable_from_runtime_nodes if node.startswith("pkg:")
    }

    # 4. Scan CLI entrypoints and propagate through top-level fractalpus/*.py facades and scripts/*.py
    cli_files = _collect_group_files(root, _CLI_GLOB_DIRS)
    direct_cli_nodes: set[str] = set()
    for py_file in cli_files:
        owner = _owner_node_of_file(py_file, root, discovered, discovered_mods, discovered_scripts)
        rel = _rel_posix(py_file, root)
        for target in _extract_imported_nodes(
            py_file, root, discovered, discovered_mods, discovered_scripts
        ):
            if target == owner:
                continue
            direct_cli_nodes.add(target)
            if target.startswith("pkg:"):
                cli_callers[target[4:]].add(rel)

    cli_mod_visited: set[str] = {
        n for n in direct_cli_nodes if n.startswith(("mod:", "script:"))
    }
    cli_queue: deque[str] = deque(sorted(cli_mod_visited))
    while cli_queue:
        curr = cli_queue.popleft()
        for nxt in sorted(graph_edges.get(curr, ())):
            if nxt.startswith(("mod:", "script:")) and nxt not in cli_mod_visited:
                cli_mod_visited.add(nxt)
                cli_queue.append(nxt)
            elif nxt.startswith("pkg:"):
                subpkg = nxt[4:]
                if not cli_callers[subpkg]:
                    cli_callers[subpkg].add(_node_transitive_label(curr))

    # 5. Scan tests
    test_files = _collect_group_files(root, _TEST_GLOB_DIRS)
    for py_file in test_files:
        rel = _rel_posix(py_file, root)
        for target in _extract_imported_subpackages(py_file, root, discovered):
            test_callers[target].add(rel)

    # 6. Classify every discovered subpackage
    subpackages_report: dict[str, dict[str, Any]] = {}
    wired_in_default_loop: list[str] = []
    hook_or_bus_wired: list[str] = []
    cli_only_shelfware: list[str] = []
    unit_only_unwired: list[str] = []

    for subpkg in discovered_list:
        is_core = subpkg in CORE_PLUMBING_SUBPACKAGES
        r_callers = sorted(runtime_callers[subpkg])
        c_callers = sorted(cli_callers[subpkg])
        t_callers = sorted(test_callers[subpkg])

        if is_core or subpkg in reachable_from_runtime:
            classification = "WIRED_IN_DEFAULT_LOOP"
            wired_in_default_loop.append(subpkg)
        elif r_callers:
            classification = "HOOK_OR_BUS_WIRED"
            hook_or_bus_wired.append(subpkg)
        elif c_callers:
            classification = "CLI_ONLY_SHELFWARE"
            cli_only_shelfware.append(subpkg)
        else:
            classification = "UNIT_ONLY_UNWIRED"
            unit_only_unwired.append(subpkg)

        subpackages_report[subpkg] = {
            "classification": classification,
            "runtime_callers": r_callers,
            "cli_callers": c_callers,
            "test_callers": t_callers,
            "is_core_plumbing": is_core,
        }

    counts = {
        "WIRED_IN_DEFAULT_LOOP": len(wired_in_default_loop),
        "HOOK_OR_BUS_WIRED": len(hook_or_bus_wired),
        "CLI_ONLY_SHELFWARE": len(cli_only_shelfware),
        "UNIT_ONLY_UNWIRED": len(unit_only_unwired),
        "total": len(discovered_list),
    }

    return {
        "repo_root": str(root),
        "subpackages": subpackages_report,
        "counts": counts,
        "cli_only_shelfware": sorted(cli_only_shelfware),
        "unit_only_unwired": sorted(unit_only_unwired),
        "wired_in_default_loop": sorted(wired_in_default_loop),
        "hook_or_bus_wired": sorted(hook_or_bus_wired),
    }


@register_organ_probe(
    id="subpackage_wiring_coverage",
    name="Subpackage Wiring Coverage (AST)",
    required=True,
    optional_until_merged=False,
    order=95,
)
def audit_subpackage_wiring_coverage(ctx: OrganProbeContext) -> dict[str, Any]:
    """Verify every discovered ``fractalpus/<subpkg>`` is wired into the active runtime loop."""
    pkg_dir = ctx.repo_root / "fractalpus"
    wiring = audit_subpackage_wiring(ctx.repo_root)

    if not pkg_dir.is_dir():
        verdict = "ACTIVE_LIVE" if ctx.has_prior_waves else "ACTIVE_DEFAULT"
        levels = {
            "l1_config_default_on": _make_level(
                "pass",
                "Target repo has no fractalpus/ package directory; no unwired subpackages.",
                {"has_fractalpus_pkg": False, "counts": wiring["counts"]},
            ),
            "l2_zero_flag_runtime": _make_level(
                "pass",
                "No functional fractalpus subpackages to wire in target repo.",
                {"counts": wiring["counts"]},
            ),
            "l3_downstream_init": _l3_level_from_shared(ctx.init_res),
            "l4_ops_receipts": _make_level(
                "pass" if ctx.has_prior_waves else "skip",
                "Synthetic/downstream repo without fractalpus/ source tree.",
                {"has_prior_waves": ctx.has_prior_waves},
            ),
        }
        return {
            "id": ctx.spec["id"],
            "name": ctx.spec["name"],
            "verdict": verdict,
            "required": bool(ctx.spec["required"]),
            "optional_until_merged": bool(ctx.spec["optional_until_merged"]),
            "levels": levels,
            "reason": "No fractalpus/ source directory in target repo; 0 unwired subpackages.",
            "remediation": "",
        }

    unwired = wiring["unit_only_unwired"]
    shelfware = wiring["cli_only_shelfware"]
    counts = wiring["counts"]

    l1_level = _make_level(
        "pass",
        (
            f"Discovered {counts['total']} fractalpus subpackages "
            f"({counts['WIRED_IN_DEFAULT_LOOP']} wired in default loop, "
            f"{counts['HOOK_OR_BUS_WIRED']} hook/bus wired, "
            f"{counts['CLI_ONLY_SHELFWARE']} CLI-only shelfware, "
            f"{counts['UNIT_ONLY_UNWIRED']} unit-only unwired)."
        ),
        {
            "counts": counts,
            "wired_in_default_loop": wiring["wired_in_default_loop"],
            "hook_or_bus_wired": wiring["hook_or_bus_wired"],
        },
    )

    if unwired:
        verdict = "UNIT_ONLY_UNWIRED"
        reason = (
            f"Unwired subpackage(s) with zero runtime or CLI callers: {', '.join(unwired)}"
        )
        remediation = (
            f"Wire {', '.join(unwired)} into the active runtime loop "
            "(hooks/, fractalpus/bus/, autopilot, sleep_engine, or an active runtime organ) "
            "or remove dead shelfware."
        )
        l2_level = _make_level(
            "fail",
            reason,
            {
                "unit_only_unwired": unwired,
                "cli_only_shelfware": shelfware,
                "counts": counts,
                "subpackages": wiring["subpackages"],
            },
        )
    elif shelfware:
        verdict = "CLI_ONLY_SHELFWARE"
        reason = (
            f"CLI-only shelfware subpackage(s) with zero runtime/hook/bus callers: "
            f"{', '.join(shelfware)}"
        )
        remediation = (
            f"Wire {', '.join(shelfware)} into an active runtime entrypoint "
            "(hooks/, fractalpus/bus/, autopilot, sleep_engine, or an active runtime organ) "
            "so it executes automatically without manual CLI invocation."
        )
        l2_level = _make_level(
            "fail",
            reason,
            {
                "cli_only_shelfware": shelfware,
                "unit_only_unwired": unwired,
                "counts": counts,
                "subpackages": wiring["subpackages"],
            },
        )
    else:
        verdict = "ACTIVE_LIVE" if ctx.has_prior_waves else "ACTIVE_DEFAULT"
        reason = (
            f"All {counts['total']} discovered fractalpus subpackages are wired into "
            "the active runtime loop."
        )
        remediation = ""
        l2_level = _make_level(
            "pass",
            reason,
            {
                "counts": counts,
                "wired_in_default_loop": wiring["wired_in_default_loop"],
                "hook_or_bus_wired": wiring["hook_or_bus_wired"],
            },
        )

    l3_level = _l3_level_from_shared(ctx.init_res)
    l4_level = _make_level(
        "pass" if ctx.has_prior_waves else "skip",
        (
            "AST wiring coverage verified against live repo with prior wave receipts."
            if ctx.has_prior_waves
            else "AST wiring coverage verified statically (no prior wave receipts yet)."
        ),
        {
            "has_prior_waves": ctx.has_prior_waves,
            "counts": counts,
        },
    )

    return {
        "id": ctx.spec["id"],
        "name": ctx.spec["name"],
        "verdict": verdict,
        "required": bool(ctx.spec["required"]),
        "optional_until_merged": bool(ctx.spec["optional_until_merged"]),
        "levels": {
            "l1_config_default_on": l1_level,
            "l2_zero_flag_runtime": l2_level,
            "l3_downstream_init": l3_level,
            "l4_ops_receipts": l4_level,
        },
        "reason": reason,
        "remediation": remediation,
    }
