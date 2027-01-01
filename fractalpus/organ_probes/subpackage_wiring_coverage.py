"""AST-based Subpackage Wiring Coverage probe for Fractalpus.

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads). Dynamically discovers every subpackage under
``<repo_root>/fractalpus/`` and verifies that functional subpackages are
transitively wired into the active runtime loop rather than stranded as
``CLI_ONLY_SHELFWARE`` or ``UNIT_ONLY_UNWIRED``.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.blood_s0_fastpath import (
    is_canonical_skip_dir,
    load_ops_cache_json,
    save_ops_cache_json,
    scan_diff_batch_fast,
)

from . import register_organ_probe
from ._common import OrganProbeContext, _l3_level_from_shared, _make_level

_AST_IMPORT_MEM_CACHE: dict[tuple[str, int, int, str], frozenset[str]] = {}
_AST_IMPORT_DISK_LOADED: set[str] = set()
_AST_IMPORT_LOCK = threading.Lock()
_REPORT_MEM_CACHE: dict[str, tuple[str, dict[str, Any]]] = {}
_REPORT_CACHE_FILENAME = "subpackage_wiring_report_cache.json"
_REPORT_CACHE_TESTS_FILENAME = "subpackage_wiring_report_cache_tests.json"
_SYMBOL_DEF_MEM_CACHE: dict[tuple[str, int, int, frozenset[str]], bool] = {}
_LEDGER_EVENTS_MEM_CACHE: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
_CORE_PLUMBING_SUBPACKAGES_CACHE: frozenset[str] | None = None


def _schema_fingerprint(
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str],
) -> str:
    h = hashlib.sha256()
    for part in (sorted(discovered_subpkgs), sorted(discovered_mods), sorted(discovered_scripts)):
        h.update(("\0".join(part) + "\n").encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def _load_disk_ast_cache(repo_root: Path, fp: str) -> None:
    root_key = f"{repo_root.resolve()}::{fp}"
    with _AST_IMPORT_LOCK:
        if root_key in _AST_IMPORT_DISK_LOADED:
            return
        _AST_IMPORT_DISK_LOADED.add(root_key)
    raw = load_ops_cache_json(repo_root, "subpackage_wiring_ast_cache.json")
    if not isinstance(raw, dict) or raw.get("fingerprint") != fp:
        return
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return
    with _AST_IMPORT_LOCK:
        for fpath_str, rec in entries.items():
            if isinstance(rec, list) and len(rec) == 3:
                mtime_ns, size, nodes = rec
                if isinstance(mtime_ns, int) and isinstance(size, int) and isinstance(nodes, list):
                    _AST_IMPORT_MEM_CACHE[(fpath_str, mtime_ns, size, fp)] = frozenset(str(n) for n in nodes)


def _save_disk_ast_cache(repo_root: Path, fp: str, root_str: str) -> None:
    with _AST_IMPORT_LOCK:
        entries = {
            fpath_str: [mtime_ns, size, sorted(nodes)]
            for (fpath_str, mtime_ns, size, entry_fp), nodes in _AST_IMPORT_MEM_CACHE.items()
            if entry_fp == fp and fpath_str.startswith(root_str)
        }
    save_ops_cache_json(
        repo_root,
        "subpackage_wiring_ast_cache.json",
        {"fingerprint": fp, "entries": entries},
    )


def run_hygiene_fast_probe(
    files: Sequence[dict[str, str]],
    *,
    repo_root: Path | str | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Run Track Q `hygiene_fast` diff scanner for organ/wiring probes."""
    return scan_diff_batch_fast(files, repo_root=repo_root, prefer_native=prefer_native)


def _code_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _file_defines_any_symbol(py_file: Path, symbols: frozenset[str]) -> bool:
    if not symbols:
        return False
    cache_key: tuple[str, int, int, frozenset[str]] | None = None
    try:
        st = os.stat(py_file)
        cache_key = (str(py_file), int(st.st_mtime_ns), int(st.st_size), symbols)
        with _AST_IMPORT_LOCK:
            cached = _SYMBOL_DEF_MEM_CACHE.get(cache_key)
        if cached is not None:
            return cached
    except OSError:
        return False
    try:
        source = py_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    matched = [sym for sym in symbols if sym in source]
    if not matched:
        with _AST_IMPORT_LOCK:
            _SYMBOL_DEF_MEM_CACHE[cache_key] = False
        return False
    pattern = "|".join(re.escape(sym) for sym in matched)
    result = bool(
        re.search(
            rf"(?m)^[ \t]*(?:async[ \t]+def|def)[ \t]+(?:{pattern})\b|^[ \t]*(?:{pattern})[ \t]*(?::[^=\n]+)?=",
            source,
        )
    )
    with _AST_IMPORT_LOCK:
        _SYMBOL_DEF_MEM_CACHE[cache_key] = result
    return result


def _is_script_loader_func(name: str | None) -> bool:
    if not name:
        return False
    low = name.lower()
    return ("script" in low and ("load" in low or "import" in low)) or "sibling" in low


def _is_module_loader_func(name: str | None) -> bool:
    if not name:
        return False
    return name in {"import_module", "find_spec"} or name.endswith("_available")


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
        for dirpath, dirnames, filenames in os.walk(str(base_dir), topdown=True):
            dirnames[:] = sorted(d for d in dirnames if not is_canonical_skip_dir(d))
            for fname in filenames:
                if fname.endswith(".py"):
                    files.append(Path(dirpath) / fname)
    except OSError:
        return []
    files.sort()
    return files


def _discover_core_plumbing_subpackages(
    repo_root: Path,
    *,
    discovered_subpkgs: Sequence[str] | None = None,
    subpkg_files: dict[str, list[Path]] | None = None,
) -> frozenset[str]:
    """Dynamically discover core plumbing subpackages without hardcoded lists."""
    plumbing: set[str] = {Path(__file__).resolve().parent.name}
    if (repo_root / "hooks").is_dir() or (repo_root / "fractalpus" / "hooks").is_dir():
        plumbing.add("hooks")

    plumbing_symbols = frozenset({"BUS_COMMAND_SPEC", "register_parser"})
    subpkgs = discovered_subpkgs if discovered_subpkgs is not None else _discover_subpackages(repo_root)
    for subpkg in subpkgs:
        if subpkg.startswith("bus") or subpkg == "commands":
            plumbing.add(subpkg)
            continue
        files = (
            subpkg_files[subpkg]
            if subpkg_files is not None and subpkg in subpkg_files
            else _iter_py_files(repo_root / "fractalpus" / subpkg)
        )
        for py_file in files:
            if _file_defines_any_symbol(py_file, plumbing_symbols):
                plumbing.add(subpkg)
                break
    return frozenset(plumbing)


def _discover_pyproject_console_files(repo_root: Path) -> list[Path]:
    """Discover console entrypoint module files from pyproject.toml and fractalpus/cli.py."""
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        if path.is_file():
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(path)

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            in_scripts = False
            for raw_line in pyproject.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    in_scripts = line == "[project.scripts]"
                    continue
                if not in_scripts:
                    continue
                match = re.match(r'^[^=]+=\s*["\']([^"\']+)["\']', line)
                if not match:
                    continue
                target_mod = match.group(1).split(":", 1)[0].strip()
                parts = [p for p in target_mod.split(".") if p]
                if len(parts) >= 2 and parts[0] == "fractalpus":
                    _add(repo_root.joinpath(*parts).with_suffix(".py"))
                    _add(repo_root.joinpath(*parts, "__init__.py"))
        except OSError:
            pass

    _add(repo_root / "fractalpus" / "cli.py")
    found.sort()
    return found


def _discover_runtime_entrypoint_files(
    repo_root: Path,
    *,
    discovered_subpkgs: Sequence[str] | None = None,
    subpkg_files: dict[str, list[Path]] | None = None,
) -> list[Path]:
    """Dynamically discover active runtime entrypoint files for ``repo_root``."""
    seen: set[str] = set()
    result: list[Path] = []

    def _add(path: Path) -> None:
        key = str(path)
        if key not in seen and path.is_file():
            seen.add(key)
            result.append(path)

    for py_file in _iter_py_files(repo_root / "hooks"):
        _add(py_file)

    for py_file in _discover_pyproject_console_files(repo_root):
        _add(py_file)

    cfg_path = repo_root / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            cfg = {}
        if isinstance(cfg, dict):
            for key, val in cfg.items():
                if isinstance(val, dict) and val.get("enabled") is True:
                    if subpkg_files is not None and key in subpkg_files:
                        for py_file in subpkg_files[key]:
                            _add(py_file)
                    else:
                        sub_dir = repo_root / "fractalpus" / key
                        if sub_dir.is_dir():
                            for py_file in _iter_py_files(sub_dir):
                                _add(py_file)

    bus_symbols = frozenset({"BUS_COMMAND_SPEC"})
    consolidation_symbols = frozenset(
        {"run_sleep_consolidation", "run_post_wave_consolidation"}
    )
    subpkgs = discovered_subpkgs if discovered_subpkgs is not None else _discover_subpackages(repo_root)
    for subpkg in subpkgs:
        sub_files = (
            subpkg_files[subpkg]
            if subpkg_files is not None and subpkg in subpkg_files
            else _iter_py_files(repo_root / "fractalpus" / subpkg)
        )
        if subpkg.startswith("bus") or any(
            _file_defines_any_symbol(py_file, bus_symbols) for py_file in sub_files
        ):
            for py_file in sub_files:
                _add(py_file)
            continue
        for py_file in sub_files:
            if _file_defines_any_symbol(py_file, consolidation_symbols):
                _add(py_file)

    result.sort()
    return result


def _discover_cli_entrypoint_files(
    repo_root: Path,
    *,
    discovered_subpkgs: Sequence[str] | None = None,
    subpkg_files: dict[str, list[Path]] | None = None,
) -> list[Path]:
    """Dynamically discover CLI entrypoint files for ``repo_root``."""
    seen: set[str] = set()
    result: list[Path] = []

    def _add(path: Path) -> None:
        key = str(path)
        if key not in seen and path.is_file():
            seen.add(key)
            result.append(path)

    for py_file in _iter_py_files(repo_root / "scripts"):
        _add(py_file)

    cli_symbols = frozenset({"register_parser"})
    subpkgs = discovered_subpkgs if discovered_subpkgs is not None else _discover_subpackages(repo_root)
    for subpkg in subpkgs:
        sub_files = (
            subpkg_files[subpkg]
            if subpkg_files is not None and subpkg in subpkg_files
            else _iter_py_files(repo_root / "fractalpus" / subpkg)
        )
        if subpkg == "commands" or any(
            _file_defines_any_symbol(py_file, cli_symbols) for py_file in sub_files
        ):
            for py_file in sub_files:
                _add(py_file)

    result.sort()
    return result


def __getattr__(name: str) -> Any:
    global _CORE_PLUMBING_SUBPACKAGES_CACHE
    if name == "CORE_PLUMBING_SUBPACKAGES":
        if _CORE_PLUMBING_SUBPACKAGES_CACHE is None:
            _CORE_PLUMBING_SUBPACKAGES_CACHE = _discover_core_plumbing_subpackages(_code_root())
        return _CORE_PLUMBING_SUBPACKAGES_CACHE
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _collect_group_files(
    repo_root: Path,
    glob_dirs: tuple[str, ...],
    explicit_files: tuple[str, ...] = (),
) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []

    for rel_dir in glob_dirs:
        for path in _iter_py_files(repo_root / rel_dir):
            key = str(path)
            if key not in seen:
                seen.add(key)
                result.append(path)

    for rel_file in explicit_files:
        path = repo_root / rel_file
        key = str(path)
        if key not in seen and path.is_file():
            seen.add(key)
            result.append(path)

    result.sort()
    return result


def _rel_posix(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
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


_IMPORT_LINE_RE = re.compile(
    r"""^[ \t]*(?:import[ \t]+([^\n#;]+)|from[ \t]+(\.+[A-Za-z0-9_.]*|[A-Za-z_][A-Za-z0-9_.]*)[ \t]+import[ \t]+(?:\(([^)]*)\)|([^\n#;]+)))""",
    re.MULTILINE,
)
_DYNAMIC_CALL_RE = re.compile(
    r"""\b([A-Za-z_][A-Za-z0-9_]*)[ \t]*\([ \t]*['"]([^'"]+)['"]"""
)


def _extract_imported_nodes(
    py_file: Path,
    repo_root: Path,
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str] = frozenset(),
    *,
    _fp: str | None = None,
) -> set[str]:
    """Scan ``py_file`` for referenced ``pkg:*`` / ``mod:*`` / ``script:*`` nodes."""
    fp = _fp if _fp is not None else _schema_fingerprint(discovered_subpkgs, discovered_mods, discovered_scripts)
    cache_key: tuple[str, int, int, str] | None = None
    try:
        st = py_file.stat()
        cache_key = (str(py_file), int(st.st_mtime_ns), int(st.st_size), fp)
        with _AST_IMPORT_LOCK:
            cached = _AST_IMPORT_MEM_CACHE.get(cache_key)
        if cached is not None:
            return set(cached)
    except OSError:
        return set()

    try:
        source = py_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()

    rel_parts: tuple[str, ...] = ()
    try:
        rel_parts = py_file.relative_to(repo_root).parts
    except ValueError:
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

    def _iter_names(raw: str) -> list[str]:
        out: list[str] = []
        for line in raw.splitlines():
            clean = line.split("#", 1)[0]
            for part in clean.split(","):
                tok = part.strip()
                if not tok:
                    continue
                first = tok.split(None, 1)[0].strip()
                if first and first != "*":
                    out.append(first)
        return out

    refs: set[str] = set()

    for m in _IMPORT_LINE_RE.finditer(source):
        imp_names, from_mod, paren_names, line_names = m.groups()
        if imp_names is not None:
            for name in _iter_names(imp_names):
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
        elif from_mod is not None:
            stripped = from_mod.lstrip(".")
            level = len(from_mod) - len(stripped)
            mod = stripped
            names = _iter_names(paren_names if paren_names is not None else (line_names or ""))
            if level == 0:
                if mod == "fractalpus":
                    for alias_name in names:
                        target = _classify_target(alias_name)
                        if target:
                            refs.add(target)
                elif mod.startswith("fractalpus."):
                    parts = mod.split(".")
                    if len(parts) >= 2:
                        target = _classify_target(parts[1])
                        if target:
                            refs.add(target)
                elif mod == "scripts":
                    for alias_name in names:
                        if alias_name in discovered_scripts:
                            refs.add(f"script:{alias_name}")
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
                            for alias_name in names:
                                target = _classify_target(alias_name)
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
                    for alias_name in names:
                        if alias_name in discovered_scripts:
                            refs.add(f"script:{alias_name}")

    if any(
        k in source
        for k in ("import_module", "find_spec", "_available", "script", "Script", "sibling", "Sibling")
    ):
        for m in _DYNAMIC_CALL_RE.finditer(source):
            func_name, arg_str = m.group(1), m.group(2).strip()
            if not arg_str:
                continue
            if _is_script_loader_func(func_name):
                stem = arg_str[8:] if arg_str.startswith("scripts.") else arg_str
                stem = stem.split(".", 1)[0]
                if stem in discovered_scripts:
                    refs.add(f"script:{stem}")
            elif _is_module_loader_func(func_name):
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

    if cache_key is not None:
        with _AST_IMPORT_LOCK:
            _AST_IMPORT_MEM_CACHE[cache_key] = frozenset(refs)
    return refs


_TEST_SUBPKG_RE = re.compile(
    r"""(?:from\s+fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b"""
    r"""|import\s+fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b"""
    r"""|from\s+fractalpus\s+import\s+([A-Za-z0-9_,\s]+)"""
    r"""|['"]fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b)"""
)


def _extract_test_subpackages_fast(
    py_file: Path,
    discovered: frozenset[str],
) -> set[str]:
    """Fast regex scan for ``fractalpus.<subpkg>`` references in test files."""
    try:
        source = py_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    if "fractalpus" not in source:
        return set()
    found: set[str] = set()
    for m in _TEST_SUBPKG_RE.finditer(source):
        g1, g2, g3, g4 = m.groups()
        cand = g1 or g2 or g4
        if cand:
            if cand in discovered:
                found.add(cand)
        elif g3:
            for part in g3.split(","):
                tok = part.strip().split(" ", 1)[0].strip()
                if tok in discovered:
                    found.add(tok)
    return found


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
        rel_parts = py_file.relative_to(repo_root).parts
    except ValueError:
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


def _scandir_py_stats(base_dir: str, out: list[str]) -> None:
    """Recursively collect ``path\\0mtime_ns\\0size\\n`` for ``*.py`` files via ``os.scandir``."""
    try:
        with os.scandir(base_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                if not is_canonical_skip_dir(entry.name):
                    _scandir_py_stats(entry.path, out)
            elif entry.name.endswith(".py") and entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                out.append(f"{entry.path}\0{st.st_mtime_ns}\0{st.st_size}\n")
        except OSError:
            continue


def _wiring_tree_fingerprint(
    repo_root: Path,
    fp: str,
    *,
    include_test_callers: bool = False,
) -> str:
    h = hashlib.sha256()
    h.update(fp.encode("utf-8"))
    h.update(f"\0include_test_callers={int(include_test_callers)}\n".encode())
    subdirs = ("fractalpus", "hooks", "scripts", "tests") if include_test_callers else ("fractalpus", "hooks", "scripts")
    parts: list[str] = []
    for sub in subdirs:
        sub_path = str(repo_root / sub)
        if os.path.isdir(sub_path):
            _scandir_py_stats(sub_path, parts)
    if parts:
        h.update("".join(parts).encode("utf-8", errors="replace"))
    pyproject = repo_root / "pyproject.toml"
    try:
        st = os.stat(pyproject)
        h.update(f"pyproject\0{st.st_mtime_ns}\0{st.st_size}\n".encode("utf-8", errors="replace"))
    except OSError:
        pass
    return h.hexdigest()[:24]


def _resolve_discovery_workers(task_count: int | None = None) -> int:
    host_budget = max(4, (os.cpu_count() or 4) * 2)
    if task_count is None:
        return host_budget
    return max(1, min(task_count, host_budget))


def audit_subpackage_wiring(
    repo_root: Path,
    *,
    include_test_callers: bool = False,
) -> dict[str, Any]:
    """Scan ``repo_root`` with Python ``ast`` and classify every ``fractalpus/<subpkg>``."""
    root = Path(repo_root).resolve()
    discovered_list = _discover_subpackages(root)
    discovered = frozenset(discovered_list)
    discovered_mods_list = _discover_top_level_modules(root)
    discovered_mods = frozenset(discovered_mods_list)
    discovered_scripts_list = _discover_scripts(root)
    discovered_scripts = frozenset(discovered_scripts_list)
    fp = _schema_fingerprint(discovered, discovered_mods, discovered_scripts)
    tree_sig = _wiring_tree_fingerprint(root, fp, include_test_callers=include_test_callers)
    root_key = f"{root}::{int(include_test_callers)}"
    report_cache_filename = _REPORT_CACHE_TESTS_FILENAME if include_test_callers else _REPORT_CACHE_FILENAME

    with _AST_IMPORT_LOCK:
        mem_hit = _REPORT_MEM_CACHE.get(root_key)
    if mem_hit is not None and mem_hit[0] == tree_sig:
        return dict(mem_hit[1])

    disk_report = load_ops_cache_json(root, report_cache_filename)
    if (
        isinstance(disk_report, dict)
        and disk_report.get("tree_sig") == tree_sig
        and isinstance(disk_report.get("report"), dict)
    ):
        rep = dict(disk_report["report"])
        with _AST_IMPORT_LOCK:
            _REPORT_MEM_CACHE[root_key] = (tree_sig, rep)
        return dict(rep)

    _load_disk_ast_cache(root, fp)

    runtime_callers: dict[str, set[str]] = {s: set() for s in discovered_list}
    cli_callers: dict[str, set[str]] = {s: set() for s in discovered_list}
    test_callers: dict[str, set[str]] = {s: set() for s in discovered_list}
    graph_edges: dict[str, set[str]] = {
        **{f"pkg:{s}": set() for s in discovered_list},
        **{f"mod:{m}": set() for m in discovered_mods_list},
        **{f"script:{sc}": set() for sc in discovered_scripts_list},
    }

    # 1. Collect subpkg files once, then discover runtime, CLI, core plumbing (and optionally tests) in parallel
    subpkg_files: dict[str, list[Path]] = {
        subpkg: _iter_py_files(root / "fractalpus" / subpkg)
        for subpkg in discovered_list
    }
    mod_files: dict[str, Path] = {
        mod: root / "fractalpus" / f"{mod}.py"
        for mod in discovered_mods_list
    }
    script_files: dict[str, Path] = {
        sc: root / "scripts" / f"{sc}.py"
        for sc in discovered_scripts_list
    }

    max_workers = _resolve_discovery_workers()
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_runtime = pool.submit(
            _discover_runtime_entrypoint_files,
            root,
            discovered_subpkgs=discovered_list,
            subpkg_files=subpkg_files,
        )
        fut_cli = pool.submit(
            _discover_cli_entrypoint_files,
            root,
            discovered_subpkgs=discovered_list,
            subpkg_files=subpkg_files,
        )
        fut_plumbing = pool.submit(
            _discover_core_plumbing_subpackages,
            root,
            discovered_subpkgs=discovered_list,
            subpkg_files=subpkg_files,
        )
        fut_tests = (
            pool.submit(_collect_group_files, root, ("tests",))
            if include_test_callers
            else None
        )

        runtime_files = fut_runtime.result()
        cli_files = fut_cli.result()
        core_plumbing = fut_plumbing.result()
        test_files = fut_tests.result() if fut_tests is not None else []

        # Deduplicate all non-test files to scan once in parallel
        unique_scan_files: list[Path] = []
        seen_scan: set[Path] = set()
        for f in runtime_files:
            if f not in seen_scan:
                seen_scan.add(f)
                unique_scan_files.append(f)
        for files in subpkg_files.values():
            for f in files:
                if f not in seen_scan:
                    seen_scan.add(f)
                    unique_scan_files.append(f)
        for f in mod_files.values():
            if f not in seen_scan:
                seen_scan.add(f)
                unique_scan_files.append(f)
        for f in script_files.values():
            if f not in seen_scan:
                seen_scan.add(f)
                unique_scan_files.append(f)
        for f in cli_files:
            if f not in seen_scan:
                seen_scan.add(f)
                unique_scan_files.append(f)

        def _scan_one(py_file: Path) -> tuple[Path, set[str]]:
            return (
                py_file,
                _extract_imported_nodes(
                    py_file, root, discovered, discovered_mods, discovered_scripts, _fp=fp
                ),
            )

        def _scan_test(py_file: Path) -> tuple[str, set[str]]:
            return (_rel_posix(py_file, root), _extract_test_subpackages_fast(py_file, discovered))

        scan_results = dict(pool.map(_scan_one, unique_scan_files))
        test_results = list(pool.map(_scan_test, test_files)) if include_test_callers else []

    # 2. Populate runtime callers and unified transitive import graph
    direct_runtime_nodes: set[str] = set()
    for py_file in runtime_files:
        owner = _owner_node_of_file(py_file, root, discovered, discovered_mods, discovered_scripts)
        rel = _rel_posix(py_file, root)
        for target in scan_results.get(py_file, ()):
            if target == owner:
                continue
            direct_runtime_nodes.add(target)
            if target.startswith("pkg:"):
                runtime_callers[target[4:]].add(rel)

    for subpkg in discovered_list:
        src = f"pkg:{subpkg}"
        for py_file in subpkg_files[subpkg]:
            for target in scan_results.get(py_file, ()):
                if target != src:
                    graph_edges[src].add(target)

    for mod in discovered_mods_list:
        src = f"mod:{mod}"
        py_file = mod_files[mod]
        for target in scan_results.get(py_file, ()):
            if target != src:
                graph_edges[src].add(target)

    for script_stem in discovered_scripts_list:
        src = f"script:{script_stem}"
        py_file = script_files[script_stem]
        for target in scan_results.get(py_file, ()):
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
    direct_cli_nodes: set[str] = set()
    for py_file in cli_files:
        owner = _owner_node_of_file(py_file, root, discovered, discovered_mods, discovered_scripts)
        rel = _rel_posix(py_file, root)
        for target in scan_results.get(py_file, ()):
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

    # 5. Populate test callers
    for rel, targets in test_results:
        for target in targets:
            test_callers[target].add(rel)

    # 6. Classify every discovered subpackage
    subpackages_report: dict[str, dict[str, Any]] = {}
    wired_in_default_loop: list[str] = []
    hook_or_bus_wired: list[str] = []
    cli_only_shelfware: list[str] = []
    unit_only_unwired: list[str] = []

    for subpkg in discovered_list:
        is_core = subpkg in core_plumbing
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

    # Lazily scan tests/ only for UNIT_ONLY_UNWIRED subpackages when include_test_callers=False
    # so zero-unwired repos (the hot path) skip tests/ traversal completely.
    if not include_test_callers and unit_only_unwired:
        unwired_set = frozenset(unit_only_unwired)
        lazy_test_files = _collect_group_files(root, ("tests",))
        for py_file in lazy_test_files:
            rel = _rel_posix(py_file, root)
            for target in _extract_test_subpackages_fast(py_file, unwired_set):
                test_callers[target].add(rel)
        for subpkg in unit_only_unwired:
            subpackages_report[subpkg]["test_callers"] = sorted(test_callers[subpkg])

    counts = {
        "WIRED_IN_DEFAULT_LOOP": len(wired_in_default_loop),
        "HOOK_OR_BUS_WIRED": len(hook_or_bus_wired),
        "CLI_ONLY_SHELFWARE": len(cli_only_shelfware),
        "UNIT_ONLY_UNWIRED": len(unit_only_unwired),
        "total": len(discovered_list),
    }

    _save_disk_ast_cache(root, fp, str(root))
    report = {
        "repo_root": str(root),
        "subpackages": subpackages_report,
        "counts": counts,
        "cli_only_shelfware": sorted(cli_only_shelfware),
        "unit_only_unwired": sorted(unit_only_unwired),
        "wired_in_default_loop": sorted(wired_in_default_loop),
        "hook_or_bus_wired": sorted(hook_or_bus_wired),
    }
    with _AST_IMPORT_LOCK:
        _REPORT_MEM_CACHE[root_key] = (tree_sig, report)
    save_ops_cache_json(root, report_cache_filename, {"tree_sig": tree_sig, "report": report})
    return report


def _extract_target_subpackages_from_changed_files(
    repo_root: Path,
    changed_files: Sequence[str | Path],
    discovered: frozenset[str],
    explicit_subpackages: Sequence[str] = (),
) -> list[str]:
    """Resolve sorted target subpackage names touched by ``changed_files`` or ``explicit_subpackages``."""
    targets: set[str] = set()
    root_resolved = repo_root.resolve()

    for raw_subpkg in explicit_subpackages:
        name = str(raw_subpkg).strip().strip("/\\")
        if name.startswith("fractalpus/"):
            name = name[len("fractalpus/"):].split("/", 1)[0]
        elif name.startswith("fractalpus."):
            name = name[len("fractalpus."):].split(".", 1)[0]
        if name and name in discovered:
            targets.add(name)

    for raw_path in changed_files:
        text = str(raw_path).strip()
        if not text:
            continue
        p = Path(text)
        rel_str: str
        if p.is_absolute():
            try:
                rel_str = p.resolve().relative_to(root_resolved).as_posix()
            except ValueError:
                rel_str = p.as_posix()
        else:
            rel_str = text.replace("\\", "/")
            while rel_str.startswith("./"):
                rel_str = rel_str[2:]
        parts = [part for part in rel_str.split("/") if part]
        if len(parts) >= 3 and parts[0] == "fractalpus" and parts[1] in discovered:
            targets.add(parts[1])

    return sorted(targets)


def audit_changed_files_wiring(
    repo_root: Path | str,
    changed_files: Sequence[str | Path] = (),
    *,
    subpackages: Sequence[str] = (),
) -> dict[str, Any]:
    """Fast diff-scoped wiring check for only the ``fractalpus/<subpkg>/`` packages touched.

    Reuses Blood S0 ``is_canonical_skip_dir`` traversal and ``.ops/.cache`` AST import
    cache when present, skipping ``tests/`` scans and stopping BFS as soon as all
    target subpackages are proven reachable from active runtime entrypoints.
    """
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    discovered_list = _discover_subpackages(root)
    discovered = frozenset(discovered_list)

    checked = _extract_target_subpackages_from_changed_files(
        root, changed_files, discovered, explicit_subpackages=subpackages
    )
    if not checked:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "verdict": "ACTIVE_DEFAULT",
            "exit_code": 0,
            "repo_root": str(root),
            "checked_subpackages": [],
            "unwired_subpackages": [],
            "cli_only_shelfware": [],
            "subpackages": {},
            "elapsed_ms": elapsed_ms,
        }

    plumbing_symbols = frozenset({"BUS_COMMAND_SPEC", "register_parser"})
    probe_pkg_name = Path(__file__).resolve().parent.name
    core_plumbing: set[str] = set()
    for subpkg in checked:
        if subpkg == probe_pkg_name or subpkg == "hooks" or subpkg == "commands" or subpkg.startswith("bus"):
            core_plumbing.add(subpkg)
            continue
        for py_file in _iter_py_files(root / "fractalpus" / subpkg):
            if _file_defines_any_symbol(py_file, plumbing_symbols):
                core_plumbing.add(subpkg)
                break

    runtime_callers: dict[str, set[str]] = {s: set() for s in checked}
    cli_callers: dict[str, set[str]] = {s: set() for s in checked}
    resolved_runtime: set[str] = {s for s in checked if s in core_plumbing}
    unresolved: set[str] = set(checked) - resolved_runtime

    if unresolved:
        discovered_mods_list = _discover_top_level_modules(root)
        discovered_mods = frozenset(discovered_mods_list)
        discovered_scripts_list = _discover_scripts(root)
        discovered_scripts = frozenset(discovered_scripts_list)
        fp = _schema_fingerprint(discovered, discovered_mods, discovered_scripts)
        _load_disk_ast_cache(root, fp)

        # 1. Fast runtime entrypoints (hooks, console scripts, cli.py, enabled config subpkgs, bus*)
        fast_runtime_files: list[Path] = []
        seen_rt: set[str] = set()

        def _add_rt(p: Path) -> None:
            k = str(p)
            if k not in seen_rt and p.is_file():
                seen_rt.add(k)
                fast_runtime_files.append(p)

        for py_file in _iter_py_files(root / "hooks"):
            _add_rt(py_file)
        for py_file in _discover_pyproject_console_files(root):
            _add_rt(py_file)
        cfg_path = root / "fractalpus.config.json"
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                cfg = {}
            if isinstance(cfg, dict):
                for key, val in cfg.items():
                    if isinstance(val, dict) and val.get("enabled") is True:
                        sub_dir = root / "fractalpus" / key
                        if sub_dir.is_dir():
                            for py_file in _iter_py_files(sub_dir):
                                _add_rt(py_file)
        for subpkg in discovered_list:
            if subpkg.startswith("bus"):
                for py_file in _iter_py_files(root / "fractalpus" / subpkg):
                    _add_rt(py_file)

        direct_runtime_nodes: set[str] = set()
        for py_file in fast_runtime_files:
            owner = _owner_node_of_file(py_file, root, discovered, discovered_mods, discovered_scripts)
            rel = _rel_posix(py_file, root)
            for target in _extract_imported_nodes(
                py_file, root, discovered, discovered_mods, discovered_scripts, _fp=fp
            ):
                if target == owner:
                    continue
                direct_runtime_nodes.add(target)
                if target.startswith("pkg:"):
                    sub = target[4:]
                    if sub in unresolved:
                        runtime_callers[sub].add(rel)
                        resolved_runtime.add(sub)
                        unresolved.discard(sub)

        # 2. Lazy BFS from runtime entrypoints (stops immediately once all targets are resolved)
        node_edges_cache: dict[str, set[str]] = {}

        def _edges_for_node(node: str) -> set[str]:
            cached = node_edges_cache.get(node)
            if cached is not None:
                return cached
            edges: set[str] = set()
            if node.startswith("pkg:"):
                sub = node[4:]
                for py_file in _iter_py_files(root / "fractalpus" / sub):
                    for tgt in _extract_imported_nodes(
                        py_file, root, discovered, discovered_mods, discovered_scripts, _fp=fp
                    ):
                        if tgt != node:
                            edges.add(tgt)
            elif node.startswith("mod:"):
                py_file = root / "fractalpus" / f"{node[4:]}.py"
                if py_file.is_file():
                    for tgt in _extract_imported_nodes(
                        py_file, root, discovered, discovered_mods, discovered_scripts, _fp=fp
                    ):
                        if tgt != node:
                            edges.add(tgt)
            elif node.startswith("script:"):
                py_file = root / "scripts" / f"{node[7:]}.py"
                if py_file.is_file():
                    for tgt in _extract_imported_nodes(
                        py_file, root, discovered, discovered_mods, discovered_scripts, _fp=fp
                    ):
                        if tgt != node:
                            edges.add(tgt)
            node_edges_cache[node] = edges
            return edges

        if unresolved:
            visited: set[str] = set(direct_runtime_nodes)
            queue: deque[str] = deque(sorted(direct_runtime_nodes))
            while queue and unresolved:
                curr = queue.popleft()
                for nxt in sorted(_edges_for_node(curr)):
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
                    if nxt.startswith("pkg:"):
                        sub = nxt[4:]
                        if sub in unresolved:
                            runtime_callers[sub].add(_node_transitive_label(curr))
                            resolved_runtime.add(sub)
                            unresolved.discard(sub)
                            if not unresolved:
                                break

        # 3. For any remaining unresolved targets, check CLI entrypoints to distinguish
        #    CLI_ONLY_SHELFWARE from UNIT_ONLY_UNWIRED.
        if unresolved:
            cli_files = _discover_cli_entrypoint_files(root)
            direct_cli_nodes: set[str] = set()
            for py_file in cli_files:
                owner = _owner_node_of_file(py_file, root, discovered, discovered_mods, discovered_scripts)
                rel = _rel_posix(py_file, root)
                for target in _extract_imported_nodes(
                    py_file, root, discovered, discovered_mods, discovered_scripts, _fp=fp
                ):
                    if target == owner:
                        continue
                    direct_cli_nodes.add(target)
                    if target.startswith("pkg:"):
                        sub = target[4:]
                        if sub in unresolved:
                            cli_callers[sub].add(rel)

            cli_mod_visited: set[str] = {
                n for n in direct_cli_nodes if n.startswith(("mod:", "script:"))
            }
            cli_queue: deque[str] = deque(sorted(cli_mod_visited))
            while cli_queue:
                curr = cli_queue.popleft()
                for nxt in sorted(_edges_for_node(curr)):
                    if nxt.startswith(("mod:", "script:")) and nxt not in cli_mod_visited:
                        cli_mod_visited.add(nxt)
                        cli_queue.append(nxt)
                    elif nxt.startswith("pkg:"):
                        sub = nxt[4:]
                        if sub in unresolved and not cli_callers[sub]:
                            cli_callers[sub].add(_node_transitive_label(curr))

        _save_disk_ast_cache(root, fp, str(root))

    subpackages_report: dict[str, dict[str, Any]] = {}
    unwired_subpackages: list[str] = []
    cli_only_shelfware: list[str] = []

    for subpkg in checked:
        is_core = subpkg in core_plumbing
        r_callers = sorted(runtime_callers[subpkg])
        c_callers = sorted(cli_callers[subpkg])
        if is_core or subpkg in resolved_runtime:
            classification = "WIRED_IN_DEFAULT_LOOP"
        elif c_callers:
            classification = "CLI_ONLY_SHELFWARE"
            cli_only_shelfware.append(subpkg)
        else:
            classification = "UNIT_ONLY_UNWIRED"
            unwired_subpackages.append(subpkg)
        subpackages_report[subpkg] = {
            "classification": classification,
            "runtime_callers": r_callers,
            "cli_callers": c_callers,
            "is_core_plumbing": is_core,
        }

    if unwired_subpackages:
        verdict = "UNIT_ONLY_UNWIRED"
        ok = False
    elif cli_only_shelfware:
        verdict = "CLI_ONLY_SHELFWARE"
        ok = False
    else:
        verdict = "ACTIVE_DEFAULT"
        ok = True

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": ok,
        "verdict": verdict,
        "exit_code": 0 if ok else 1,
        "repo_root": str(root),
        "checked_subpackages": checked,
        "unwired_subpackages": sorted(unwired_subpackages),
        "cli_only_shelfware": sorted(cli_only_shelfware),
        "subpackages": subpackages_report,
        "elapsed_ms": elapsed_ms,
    }


_VERIFIED_STATE_PRIORITY: dict[str, int] = {
    "CONSUMED": 1,
    "EFFECTIVE": 2,
}


def _pick_higher_verified_state(first: str | None, second: str | None) -> str | None:
    if first == "EFFECTIVE" or second == "EFFECTIVE":
        return "EFFECTIVE"
    if first == "CONSUMED" or second == "CONSUMED":
        return "CONSUMED"
    return None


def _subpkg_verified_state(
    subpkg: str,
    verified_state_by_organ: dict[str, str],
) -> str | None:
    """Return highest verified state matching ``subpkg``, ``fractalpus.<subpkg>``, or prefix."""
    best: str | None = None
    exact_keys = (subpkg, f"fractalpus.{subpkg}")
    prefix = f"fractalpus.{subpkg}."
    for oid, state in verified_state_by_organ.items():
        if oid in exact_keys or oid.startswith(prefix):
            if state == "EFFECTIVE":
                return "EFFECTIVE"
            if state == "CONSUMED":
                best = "CONSUMED"
    return best


def _is_subsystem_entry(eid: str, eorgan: str, entry: dict[str, Any]) -> bool:
    return (
        entry.get("kind") == "subsystem"
        or eid.startswith("subsystem:")
        or eorgan.startswith("subsystem:")
    )


def _merge_backlog_entry(
    prev: dict[str, Any],
    raw: dict[str, Any],
    *,
    item_id: str,
    source: str,
    owner_scope: str,
    owner: str,
    now: str,
    lifecycle_statuses: frozenset[str],
    default_classification: str,
    default_gap_type: str,
) -> tuple[dict[str, Any], bool]:
    """Merge an incoming backlog entry while preserving invariant and history fields."""
    prev_owner = str(prev.get("owner") or "").strip()
    prev_owners = [
        str(x)
        for x in (prev.get("previous_owners") or [])
        if isinstance(x, str) and x.strip()
    ]
    incoming_owner = str(raw.get("owner") or prev_owner or owner).strip() or "org"
    if prev_owner and prev_owner != incoming_owner and prev_owner not in prev_owners:
        prev_owners.append(prev_owner)

    sources = [
        str(x)
        for x in (prev.get("sources") or [])
        if isinstance(x, str) and x.strip()
    ]
    if source and source not in sources:
        sources.append(source)

    raw_status = str(raw.get("status") or "").strip()
    lifecycle_status = raw_status if raw_status in lifecycle_statuses else "open"
    discovery_status = str(
        raw.get("discovery_status")
        or (raw_status if raw_status and raw_status not in lifecycle_statuses else "")
        or prev.get("discovery_status")
        or ""
    ).strip()

    merged: dict[str, Any] = dict(prev)
    merged.update(
        {
            "item_id": item_id,
            "organ_id": str(raw.get("organ_id") or prev.get("organ_id") or item_id),
            "kind": str(raw.get("kind") or prev.get("kind") or "organ"),
            "rel_path": str(raw.get("rel_path") or prev.get("rel_path") or ""),
            "classification": str(
                raw.get("classification")
                or prev.get("classification")
                or default_classification
            ).strip(),
            "gap_type": str(
                raw.get("gap_type") or prev.get("gap_type") or default_gap_type
            ).strip(),
            "status": lifecycle_status,
            "discovery_status": discovery_status,
            "operational_credit": 0.0,
            "compost_eligible": False,
            "owner": incoming_owner,
            "owner_scope": str(prev.get("owner_scope") or owner_scope),
            "previous_owners": prev_owners,
            "recommended_action": str(
                raw.get("recommended_action")
                or prev.get("recommended_action")
                or "diagnose_and_integrate"
            ),
            "diagnostic_checks": [
                str(c)
                for c in (
                    raw.get("diagnostic_checks")
                    or prev.get("diagnostic_checks")
                    or "check_trigger check_discovery check_consumer".split()
                )
                if isinstance(c, str) and c.strip()
            ],
            "first_seen_utc": str(prev.get("first_seen_utc") or now),
            "last_seen_utc": str(prev.get("last_seen_utc") or now),
            "seen_count": int(prev.get("seen_count", 0)),
            "sources": sources,
            "reason": str(raw.get("reason") or prev.get("reason") or ""),
            "depends_on": [
                str(d)
                for d in (raw.get("depends_on") or prev.get("depends_on") or [])
                if isinstance(d, str) and d.strip()
            ],
        }
    )
    if "decision_effect_state" in raw:
        merged["decision_effect_state"] = raw["decision_effect_state"]

    is_new = not prev
    if is_new:
        did_change = True
    else:
        did_change = any(
            merged.get(k) != prev.get(k)
            for k in merged
            if k not in {"last_seen_utc", "seen_count"}
        )

    if did_change:
        merged["last_seen_utc"] = now
        merged["seen_count"] = int(prev.get("seen_count", 0)) + 1
        if merged.get("status") == "resolved" and not merged.get("resolved_at_utc"):
            merged["resolved_at_utc"] = now

    return merged, did_change


def sync_wiring_coverage_to_integration_backlog(
    repo_root: Path,
    ops_dir: Path | None = None,
    *,
    wiring: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Sync AST wiring coverage and 4-gate verified ledger effects to integration backlog."""
    from fractalpus.effective_work import (
        INTEGRATION_BACKLOG_FILENAME,
        INTEGRATION_BACKLOG_SCHEMA_VERSION,
        STATUS_ACTIVE_EFFECTIVE,
        STATUS_INTEGRATION_GAP,
        STATUS_UNREALIZED_POTENTIAL,
        _LIFECYCLE_STATUSES,
        _atomic_write_json,
        _backlog_lock,
        _read_backlog_strict,
        _utc_now_iso,
        evaluate_decision_effect_gates,
    )
    from fractalpus.octopus_ledger.emitter import LEDGER_FILENAME, read_ledger_events

    root = Path(repo_root).resolve()
    target_ops = Path(ops_dir).resolve() if ops_dir is not None else root / ".ops"
    target_ledger = (
        Path(ledger_path).resolve()
        if ledger_path is not None
        else target_ops / LEDGER_FILENAME
    )
    wiring_report = wiring if isinstance(wiring, dict) else audit_subpackage_wiring(root)
    subpackages_map = (
        wiring_report.get("subpackages")
        if isinstance(wiring_report.get("subpackages"), dict)
        else {}
    )

    events: list[dict[str, Any]]
    ledger_cache_key: tuple[str, int, int] | None = None
    try:
        st = os.stat(target_ledger)
        ledger_cache_key = (str(target_ledger), int(st.st_mtime_ns), int(st.st_size))
        with _AST_IMPORT_LOCK:
            cached_events = _LEDGER_EVENTS_MEM_CACHE.get(ledger_cache_key)
    except OSError:
        cached_events = None
    if cached_events is not None:
        events = cached_events
    else:
        events = read_ledger_events(ledger_path=target_ledger)
        if ledger_cache_key is not None:
            with _AST_IMPORT_LOCK:
                _LEDGER_EVENTS_MEM_CACHE[ledger_cache_key] = events
    verified_effects_count = 0
    verified_state_by_organ: dict[str, str] = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        verdict = evaluate_decision_effect_gates(event)
        eff_state = str(verdict.get("effective_state") or "").strip().upper()
        if eff_state not in _VERIFIED_STATE_PRIORITY:
            continue
        verified_effects_count += 1
        raw_oid = (
            event.get("organ_id")
            or event.get("capability_id")
            or verdict.get("producer_id")
        )
        oid = str(raw_oid).strip() if raw_oid is not None else ""
        if not oid:
            continue
        prev_st = verified_state_by_organ.get(oid)
        if prev_st is None or _VERIFIED_STATE_PRIORITY[eff_state] > _VERIFIED_STATE_PRIORITY.get(prev_st, 0):
            verified_state_by_organ[oid] = eff_state

    consumed_ids = sorted(
        oid for oid, st in verified_state_by_organ.items() if st == "CONSUMED"
    )
    wired_active_ids = sorted(verified_state_by_organ.keys())

    resolved_ids: set[str] = set()
    resolved_verified_state: dict[str, str] = dict(verified_state_by_organ)

    upsert_entries: list[dict[str, Any]] = []
    for organ_id in sorted(verified_state_by_organ):
        state = verified_state_by_organ[organ_id]
        is_subpkg = organ_id in subpackages_map
        upsert_entries.append(
            {
                "item_id": organ_id,
                "organ_id": organ_id,
                "kind": "subpackage" if is_subpkg else "organ",
                "rel_path": f"fractalpus/{organ_id}" if is_subpkg else "",
                "classification": STATUS_ACTIVE_EFFECTIVE,
                "gap_type": STATUS_INTEGRATION_GAP,
                "status": "resolved",
                "discovery_status": "WIRED_ACTIVE",
                "decision_effect_state": state,
                "reason": f"Verified 4-gate DecisionEffectV1 state={state}.",
                "recommended_action": "keep_compounding",
            }
        )
        resolved_ids.add(organ_id)

    open_gap_id_set: set[str] = set()
    gap_groups = (
        (
            "UNIT_ONLY_UNWIRED",
            wiring_report.get("unit_only_unwired") or [],
            "Subpackage has zero runtime or CLI callers (UNIT_ONLY_UNWIRED).",
        ),
        (
            "CLI_ONLY_SHELFWARE",
            wiring_report.get("cli_only_shelfware") or [],
            "Subpackage has only CLI callers and zero runtime callers (CLI_ONLY_SHELFWARE).",
        ),
    )
    for discovery_status, subpkgs, gap_reason in gap_groups:
        for subpkg in subpkgs:
            matched_state = _subpkg_verified_state(subpkg, verified_state_by_organ)
            if matched_state is not None:
                resolved_ids.add(subpkg)
                resolved_verified_state[subpkg] = (
                    _pick_higher_verified_state(
                        resolved_verified_state.get(subpkg), matched_state
                    )
                    or matched_state
                )
                continue
            if subpkg in open_gap_id_set:
                continue
            open_gap_id_set.add(subpkg)
            upsert_entries.append(
                {
                    "item_id": subpkg,
                    "organ_id": subpkg,
                    "kind": "subpackage",
                    "rel_path": f"fractalpus/{subpkg}",
                    "classification": STATUS_UNREALIZED_POTENTIAL,
                    "gap_type": STATUS_INTEGRATION_GAP,
                    "status": "open",
                    "discovery_status": discovery_status,
                    "reason": gap_reason,
                    "recommended_action": "diagnose_and_integrate",
                    "diagnostic_checks": "check_trigger check_discovery check_consumer".split(),
                }
            )

    backlog_path = target_ops / INTEGRATION_BACKLOG_FILENAME
    now = _utc_now_iso()
    changed = False
    with _backlog_lock(backlog_path):
        file_existed = backlog_path.is_file()
        data = _read_backlog_strict(backlog_path)
        owner_scope = str(data.get("owner_scope") or "org")
        store: dict[str, dict[str, Any]] = {
            k: dict(v)
            for k, v in (data.get("entries") or {}).items()
            if isinstance(k, str) and isinstance(v, dict)
        }

        # 1. Merge upserts into the locked snapshot (never clobber subsystem:* entries).
        for raw in upsert_entries:
            item_id = str(raw.get("item_id") or raw.get("organ_id") or "").strip()
            if not item_id:
                continue
            prev = store.get(item_id, {})
            eorgan = str(raw.get("organ_id") or prev.get("organ_id") or item_id).strip()
            if prev and _is_subsystem_entry(item_id, eorgan, prev):
                continue
            merged, did_change = _merge_backlog_entry(
                prev,
                raw,
                item_id=item_id,
                source="subpackage_wiring_coverage",
                owner_scope=owner_scope,
                owner="org",
                now=now,
                lifecycle_statuses=_LIFECYCLE_STATUSES,
                default_classification=STATUS_UNREALIZED_POTENTIAL,
                default_gap_type=STATUS_INTEGRATION_GAP,
            )
            store[item_id] = merged
            if did_change:
                changed = True

        # 2. Pass 1: Resolve verified non-subsystem entries in store.
        subsystem_items: list[tuple[str, str, dict[str, Any]]] = []
        for raw_key, entry in store.items():
            eid = str(entry.get("item_id") or raw_key).strip()
            eorgan = str(entry.get("organ_id") or eid).strip()
            if _is_subsystem_entry(eid, eorgan, entry):
                subsystem_items.append((raw_key, eid, entry))
                continue

            matched_state: str | None = None
            is_subpkg_entry = entry.get("kind") == "subpackage"
            for candidate in (eid, eorgan):
                if not candidate:
                    continue
                matched_state = _pick_higher_verified_state(
                    matched_state, verified_state_by_organ.get(candidate)
                )
                if is_subpkg_entry or candidate in subpackages_map:
                    matched_state = _pick_higher_verified_state(
                        matched_state,
                        _subpkg_verified_state(candidate, verified_state_by_organ),
                    )
            if matched_state is None:
                continue

            target_state = (
                _pick_higher_verified_state(
                    resolved_verified_state.get(eid), matched_state
                )
                or matched_state
            )
            if eid:
                resolved_ids.add(eid)
                resolved_verified_state[eid] = target_state

            prev_snapshot = dict(entry)
            updates = {
                "discovery_status": "WIRED_ACTIVE",
                "decision_effect_state": target_state,
                "compost_eligible": False,
                "operational_credit": 0.0,
                "status": "resolved",
            }
            entry.update(updates)
            if any(entry.get(k) != prev_snapshot.get(k) for k in updates):
                if prev_snapshot.get("status") != "resolved" or not entry.get("resolved_at_utc"):
                    entry["resolved_at_utc"] = now
                entry["last_seen_utc"] = now
                changed = True

        # 3. Pass 2: Resolve subsystem:* entries ONLY when ALL depends_on are wired/resolved
        #    (or, when depends_on is empty, when the subsystem itself has an exact verified state).
        for raw_key, eid, entry in subsystem_items:
            eorgan = str(entry.get("organ_id") or eid).strip()
            raw_deps = entry.get("depends_on")
            deps = [
                str(d).strip()
                for d in (raw_deps if isinstance(raw_deps, list) else [])
                if isinstance(d, str) and d.strip()
            ]
            if deps:
                all_deps_resolved = True
                dep_states: list[str | None] = []
                for dep in deps:
                    dep_entry = store.get(dep)
                    dep_in_open_gap = dep in open_gap_id_set
                    if not dep_in_open_gap and dep.startswith("fractalpus."):
                        parts = dep.split(".")
                        if len(parts) >= 2 and parts[1] in open_gap_id_set:
                            dep_in_open_gap = True
                    dep_is_open = (
                        isinstance(dep_entry, dict) and dep_entry.get("status") == "open"
                    )
                    dep_state = _pick_higher_verified_state(
                        resolved_verified_state.get(dep),
                        verified_state_by_organ.get(dep),
                    )
                    if (
                        dep_state is None
                        and isinstance(dep_entry, dict)
                        and dep_entry.get("status") == "resolved"
                    ):
                        es = str(dep_entry.get("decision_effect_state") or "").strip().upper()
                        if es in _VERIFIED_STATE_PRIORITY:
                            dep_state = es
                    dep_is_resolved = (dep_state is not None) or (
                        isinstance(dep_entry, dict)
                        and dep_entry.get("status") == "resolved"
                    )
                    if dep_in_open_gap or dep_is_open or not dep_is_resolved:
                        all_deps_resolved = False
                        break
                    dep_states.append(dep_state)

                if not all_deps_resolved:
                    if eid in resolved_ids:
                        resolved_ids.discard(eid)
                    if eid in resolved_verified_state:
                        resolved_verified_state.pop(eid, None)
                    if entry.get("status") not in _LIFECYCLE_STATUSES:
                        entry["status"] = "open"
                        entry["last_seen_utc"] = now
                        changed = True
                    continue

                exact_state = _pick_higher_verified_state(
                    verified_state_by_organ.get(eid),
                    verified_state_by_organ.get(eorgan),
                )
                if exact_state is not None:
                    sub_state: str | None = exact_state
                elif all(st in _VERIFIED_STATE_PRIORITY for st in dep_states):
                    sub_state = (
                        "EFFECTIVE"
                        if all(st == "EFFECTIVE" for st in dep_states)
                        else "CONSUMED"
                    )
                else:
                    sub_state = None

                if eid:
                    resolved_ids.add(eid)
                    if sub_state is not None:
                        resolved_verified_state[eid] = sub_state

                prev_snapshot = dict(entry)
                updates: dict[str, Any] = {
                    "compost_eligible": False,
                    "operational_credit": 0.0,
                    "status": "resolved",
                }
                if sub_state is not None:
                    updates["discovery_status"] = "WIRED_ACTIVE"
                    updates["decision_effect_state"] = sub_state
                entry.update(updates)
                if any(entry.get(k) != prev_snapshot.get(k) for k in updates):
                    if prev_snapshot.get("status") != "resolved" or not entry.get("resolved_at_utc"):
                        entry["resolved_at_utc"] = now
                    entry["last_seen_utc"] = now
                    changed = True
            else:
                exact_state = _pick_higher_verified_state(
                    verified_state_by_organ.get(eid),
                    verified_state_by_organ.get(eorgan),
                )
                if exact_state is None:
                    continue
                if eid:
                    resolved_ids.add(eid)
                    resolved_verified_state[eid] = exact_state
                prev_snapshot = dict(entry)
                updates = {
                    "discovery_status": "WIRED_ACTIVE",
                    "decision_effect_state": exact_state,
                    "compost_eligible": False,
                    "operational_credit": 0.0,
                    "status": "resolved",
                }
                entry.update(updates)
                if any(entry.get(k) != prev_snapshot.get(k) for k in updates):
                    if prev_snapshot.get("status") != "resolved" or not entry.get("resolved_at_utc"):
                        entry["resolved_at_utc"] = now
                    entry["last_seen_utc"] = now
                    changed = True

        entry_count = len(store)
        open_count = sum(
            1
            for item in store.values()
            if isinstance(item, dict) and item.get("status") == "open"
        )
        if changed or not file_existed:
            payload: dict[str, Any] = {
                "schema_version": INTEGRATION_BACKLOG_SCHEMA_VERSION,
                "owner_scope": owner_scope,
                "updated_at_utc": now,
                "entry_count": entry_count,
                "open_count": open_count,
                "entries": store,
            }
            _atomic_write_json(backlog_path, payload)

    return {
        "backlog_path": str(backlog_path),
        "changed": changed,
        "resolved_ids": sorted(resolved_ids),
        "wired_active_ids": wired_active_ids,
        "consumed_ids": consumed_ids,
        "open_gap_ids": sorted(open_gap_id_set),
        "verified_effects_count": verified_effects_count,
        "entry_count": entry_count,
        "open_count": open_count,
    }


def dogfood_subpackage_wiring_coverage(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Zero-mock dogfood exercise for AST subpackage wiring coverage."""
    del active_cfg
    t0 = time.perf_counter()

    if (package_root / "fractalpus").is_dir():
        target_root = package_root
        target_kind = "package_root"
    else:
        target_root = sandbox_root / ".ops" / "dogfood_wiring"
        pkg_dir = target_root / "fractalpus"
        organ_dir = pkg_dir / "dogfood_organ"
        organ_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "cli.py").write_text(
            "from fractalpus.dogfood_organ import core\n\ndef main() -> int:\n    return core.ping()\n",
            encoding="utf-8",
        )
        (organ_dir / "__init__.py").write_text("", encoding="utf-8")
        (organ_dir / "core.py").write_text(
            "def ping() -> int:\n    return 1\n",
            encoding="utf-8",
        )
        target_kind = "sandbox_dogfood"

    wiring = audit_subpackage_wiring(target_root)
    elapsed_ms = max(0.001, (time.perf_counter() - t0) * 1000.0)

    unwired = wiring["unit_only_unwired"]
    shelfware = wiring["cli_only_shelfware"]
    counts = wiring["counts"]
    total_count = int(counts["total"])
    wired_count = len(wiring["wired_in_default_loop"]) + len(wiring["hook_or_bus_wired"])
    ok = unwired == [] and shelfware == []

    return {
        "ok": ok,
        "detail": (
            f"AST wiring audit verified {wired_count}/{total_count} subpackages wired "
            f"(unwired={len(unwired)}, cli_only={len(shelfware)}, target={target_kind})."
        ),
        "elapsed_ms": round(elapsed_ms, 3),
        "evidence": {
            "target_kind": target_kind,
            "total_subpackages": total_count,
            "wired_subpackages": wired_count,
            "unit_only_unwired": unwired,
            "cli_only_shelfware": shelfware,
            "counts": counts,
        },
    }


@register_organ_probe(
    id="subpackage_wiring_coverage",
    name="Subpackage Wiring Coverage (AST)",
    required=True,
    optional_until_merged=False,
    order=95,
    dogfood_fn=dogfood_subpackage_wiring_coverage,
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

    ops_dir = ctx.repo_root / ".ops"
    persist_backlog = getattr(ctx, "persist_backlog", True) is not False
    synced_open_gaps: int | None = None
    sync_changed = False
    if ops_dir.is_dir() and persist_backlog:
        try:
            sync_res = sync_wiring_coverage_to_integration_backlog(
                ctx.repo_root,
                ops_dir=ops_dir,
                wiring=wiring,
            )
            if isinstance(sync_res, dict):
                synced_open_gaps = len(sync_res.get("open_gap_ids") or ())
                sync_changed = sync_res.get("changed") is True
        except Exception:
            sync_changed = False

    if sync_changed:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            organ_id = "fractalpus.organ_probes.subpackage_wiring_coverage"
            record_organ_activation(
                organ_id,
                phase="organ_audit",
                invoked=True,
                effective=True,
                ops_dir=ops_dir,
                kind="organ_probe",
                provenance="live_execution",
                decision_contract={
                    "schema_version": "DecisionContractV1",
                    "producer_id": organ_id,
                    "identified_consumer": "fractalpus.organ_activation_audit",
                    "activation_mechanism": "organ_probes.audit_subpackage_wiring_coverage",
                    "default_on": True,
                    "provenance": "live_execution",
                },
                decision_effect={
                    "schema_version": "DecisionEffectV1",
                    "producer_id": organ_id,
                    "identified_consumer": "fractalpus.organ_activation_audit",
                    "claimed_state": "EFFECTIVE",
                    "provenance": "live_execution",
                    "behavioral_delta": {
                        "changed": True,
                        "certified_by": "fractalpus.organ_activation_audit",
                        "verdict": verdict,
                        "synced_open_gaps": synced_open_gaps,
                    },
                },
            )
        except Exception:
            pass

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
