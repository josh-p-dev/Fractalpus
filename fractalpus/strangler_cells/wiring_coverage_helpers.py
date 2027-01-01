"""Cohesive pure AST/discovery/backlog helper cells extracted from ``subpackage_wiring_coverage.py``.

GU-3 #9202 (Epic #9193) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.organ_probes.subpackage_wiring_coverage``.
- Pure Python 3.10+ stdlib + ``is_canonical_skip_dir`` from ``blood_s0_fastpath``.
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.blood_s0_fastpath import is_canonical_skip_dir

IMPORT_LINE_RE = re.compile(
    r"""^[ \t]*(?:import[ \t]+([^\n#;]+)|from[ \t]+(\.+[A-Za-z0-9_.]*|[A-Za-z_][A-Za-z0-9_.]*)[ \t]+import[ \t]+(?:\(([^)]*)\)|([^\n#;]+)))""",
    re.MULTILINE,
)
DYNAMIC_CALL_RE = re.compile(
    r"""\b([A-Za-z_][A-Za-z0-9_]*)[ \t]*\([ \t]*['"]([^'"]+)['"]"""
)
TEST_SUBPKG_RE = re.compile(
    r"""(?:from\s+fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b"""
    r"""|import\s+fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b"""
    r"""|from\s+fractalpus\s+import\s+([A-Za-z0-9_,\s]+)"""
    r"""|['"]fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b)"""
)

VERIFIED_STATE_PRIORITY: dict[str, int] = {
    "CONSUMED": 1,
    "EFFECTIVE": 2,
}

__all__ = [
    "DYNAMIC_CALL_RE",
    "IMPORT_LINE_RE",
    "TEST_SUBPKG_RE",
    "VERIFIED_STATE_PRIORITY",
    "call_func_name",
    "collect_group_files",
    "discover_pyproject_console_files",
    "discover_scripts",
    "discover_subpackages",
    "discover_top_level_modules",
    "extract_imported_nodes_from_source",
    "extract_target_subpackages_from_changed_files",
    "extract_test_subpackages_fast",
    "is_module_loader_func",
    "is_script_loader_func",
    "is_subsystem_entry",
    "iter_py_files",
    "merge_backlog_entry",
    "node_transitive_label",
    "owner_node_of_file",
    "pick_higher_verified_state",
    "rel_posix",
    "resolve_discovery_workers",
    "scandir_py_stats",
    "schema_fingerprint",
    "subpkg_of_file",
    "subpkg_verified_state",
    "wiring_tree_fingerprint",
]


def schema_fingerprint(
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str],
) -> str:
    """Compute a stable 16-hex fingerprint over discovered subpackages, modules, and scripts."""
    h = hashlib.sha256()
    for part in (sorted(discovered_subpkgs), sorted(discovered_mods), sorted(discovered_scripts)):
        h.update(("\0".join(part) + "\n").encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def is_script_loader_func(name: str | None) -> bool:
    """Return True if ``name`` looks like a dynamic script loader function."""
    if not name:
        return False
    low = name.lower()
    return ("script" in low and ("load" in low or "import" in low)) or "sibling" in low


def is_module_loader_func(name: str | None) -> bool:
    """Return True if ``name`` looks like a dynamic module loader function."""
    if not name:
        return False
    return name in {"import_module", "find_spec"} or name.endswith("_available")


def discover_subpackages(repo_root: Path) -> list[str]:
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


def discover_top_level_modules(repo_root: Path) -> list[str]:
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


def discover_scripts(repo_root: Path) -> list[str]:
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


def iter_py_files(base_dir: Path) -> list[Path]:
    """Walk ``base_dir`` and return sorted ``*.py`` paths, skipping canonical skip dirs."""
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


def discover_pyproject_console_files(repo_root: Path) -> list[Path]:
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


def collect_group_files(
    repo_root: Path,
    glob_dirs: tuple[str, ...],
    explicit_files: tuple[str, ...] = (),
) -> list[Path]:
    """Collect sorted unique ``*.py`` files from ``glob_dirs`` and ``explicit_files``."""
    seen: set[str] = set()
    result: list[Path] = []

    for rel_dir in glob_dirs:
        for path in iter_py_files(repo_root / rel_dir):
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


def rel_posix(path: Path, repo_root: Path) -> str:
    """Return ``path`` relative to ``repo_root`` using POSIX separators."""
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()


def call_func_name(call: ast.Call) -> str | None:
    """Extract the bare function or attribute name from an ``ast.Call`` node."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def extract_imported_nodes_from_source(
    source: str,
    rel_parts: tuple[str, ...],
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str] = frozenset(),
) -> set[str]:
    """Scan Python ``source`` for referenced ``pkg:*`` / ``mod:*`` / ``script:*`` nodes."""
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

    for m in IMPORT_LINE_RE.finditer(source):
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
        for m in DYNAMIC_CALL_RE.finditer(source):
            func_name, arg_str = m.group(1), m.group(2).strip()
            if not arg_str:
                continue
            if is_script_loader_func(func_name):
                stem = arg_str.removeprefix("scripts.")
                stem = stem.split(".", 1)[0]
                if stem in discovered_scripts:
                    refs.add(f"script:{stem}")
            elif is_module_loader_func(func_name):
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


def extract_test_subpackages_fast(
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
    for m in TEST_SUBPKG_RE.finditer(source):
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


def subpkg_of_file(py_file: Path, repo_root: Path) -> str | None:
    """Return the direct ``fractalpus/<subpkg>`` name containing ``py_file``, if any."""
    try:
        rel_parts = py_file.resolve().relative_to(repo_root.resolve()).parts
    except ValueError:
        return None
    if len(rel_parts) >= 3 and rel_parts[0] == "fractalpus":
        return rel_parts[1]
    return None


def owner_node_of_file(
    py_file: Path,
    repo_root: Path,
    discovered_subpkgs: frozenset[str],
    discovered_mods: frozenset[str],
    discovered_scripts: frozenset[str] = frozenset(),
) -> str | None:
    """Return the graph node ID owning ``py_file`` (``pkg:*``, ``mod:*``, or ``script:*``)."""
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


def node_transitive_label(node: str) -> str:
    """Format a human-readable transitive caller label for graph ``node``."""
    if node.startswith("mod:"):
        return f"fractalpus/{node[4:]}.py (transitive)"
    if node.startswith("pkg:"):
        return f"fractalpus/{node[4:]}/ (transitive)"
    if node.startswith("script:"):
        return f"scripts/{node[7:]}.py (transitive)"
    return f"{node} (transitive)"


def scandir_py_stats(base_dir: str, out: list[str]) -> None:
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
                    scandir_py_stats(entry.path, out)
            elif entry.name.endswith(".py") and entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                out.append(f"{entry.path}\0{st.st_mtime_ns}\0{st.st_size}\n")
        except OSError:
            continue


def wiring_tree_fingerprint(
    repo_root: Path,
    fp: str,
    *,
    include_test_callers: bool = False,
) -> str:
    """Compute a 24-hex fingerprint over repo Python source tree stat metadata."""
    h = hashlib.sha256()
    h.update(fp.encode("utf-8"))
    h.update(f"\0include_test_callers={int(include_test_callers)}\n".encode())
    subdirs = ("fractalpus", "hooks", "scripts", "tests") if include_test_callers else ("fractalpus", "hooks", "scripts")
    parts: list[str] = []
    for sub in subdirs:
        sub_path = str(repo_root / sub)
        if os.path.isdir(sub_path):
            scandir_py_stats(sub_path, parts)
    if parts:
        h.update("".join(parts).encode("utf-8", errors="replace"))
    pyproject = repo_root / "pyproject.toml"
    try:
        st = os.stat(pyproject)
        h.update(f"pyproject\0{st.st_mtime_ns}\0{st.st_size}\n".encode("utf-8", errors="replace"))
    except OSError:
        pass
    return h.hexdigest()[:24]


def resolve_discovery_workers(task_count: int | None = None) -> int:
    """Compute host-CPU-derived thread pool worker count for discovery scans."""
    host_budget = max(4, (os.cpu_count() or 4) * 2)
    if task_count is None:
        return host_budget
    return max(1, min(task_count, host_budget))


def extract_target_subpackages_from_changed_files(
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


def pick_higher_verified_state(first: str | None, second: str | None) -> str | None:
    """Return the higher-priority verified decision-effect state (``EFFECTIVE`` > ``CONSUMED``)."""
    if first == "EFFECTIVE" or second == "EFFECTIVE":
        return "EFFECTIVE"
    if first == "CONSUMED" or second == "CONSUMED":
        return "CONSUMED"
    return None


def subpkg_verified_state(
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


def is_subsystem_entry(eid: str, eorgan: str, entry: dict[str, Any]) -> bool:
    """Return True if a backlog entry represents a composite subsystem."""
    return (
        entry.get("kind") == "subsystem"
        or eid.startswith("subsystem:")
        or eorgan.startswith("subsystem:")
    )


def merge_backlog_entry(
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
                    or ["check_trigger", "check_discovery", "check_consumer"]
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
