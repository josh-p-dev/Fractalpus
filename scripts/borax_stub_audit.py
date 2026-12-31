"""Borax anti-stub and compounding-engine wiring audit for Fractalpus.

Pure Python 3.10+ standard library, zero third-party dependencies.

Detects four mechanical alarm classes:
  1. DEAD_SHELFWARE_ENGINE (P1, or P0 for core compounding engines)
  2. STUB_HANDLER_IN_PROD (P0)
  3. SYNTHETIC_THEATER_LIVE_CLAIM (P0)
  4. HOOK_UNREGISTERED_IN_MANIFEST (P1)

CLI:
  python -B scripts/borax_stub_audit.py [--repo-root .] [--json] [--summary] [--strict] [--fail-on-p0]
"""

from __future__ import annotations

import argparse
import ast
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:
    tomllib = None

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        import importlib.util as _importlib_util

        loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = _importlib_util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent,
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":")) + "\n")

SCHEMA_VERSION = "1.0"

CORE_COMPOUNDING_ENGINES: frozenset[str] = frozenset(
    {
        "skill_compiler",
        "trace_jit",
        "evolve_engine",
        "blackboard_g1",
        "cognitive_profiler",
        "federated_tablets",
    }
)

EXCLUDED_MODULE_STEMS: frozenset[str] = frozenset(
    {
        "__init__",
        "__main__",
    }
)

STUB_VALUE_MARKERS: frozenset[str] = frozenset(
    {
        "stub",
        "placeholder",
        "mock",
        "not_implemented",
        "todo",
    }
)

SYNTHETIC_FIXTURE_MARKERS: frozenset[str] = frozenset(
    {
        "wal-hygiene-001",
        "DEFAULT_SEED_SCARS",
        "isolated_control_plane_simulated",
        "deterministic_seed",
    }
)

NON_LIVE_EVIDENCE_CLASSES: frozenset[str] = frozenset(
    {
        "synthetic_smoke",
        "mock_only",
        "degraded",
    }
)

PROVENANCE_GUARD_NAMES: frozenset[str] = frozenset(
    {
        "evidence_class",
        "provenance",
        "is_live_external",
        "live_external_receipt",
        "live_local_os_or_fs",
    }
)


@dataclass(frozen=True)
class BoraxAlarm:
    alarm_class: str
    severity: str  # "P0" | "P1"
    path: str  # repo-relative POSIX str
    line: int  # 1-based
    symbol: str
    message: str
    remediation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "alarm_class": self.alarm_class,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "symbol": self.symbol,
            "message": self.message,
            "remediation": self.remediation,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False)


@dataclass(frozen=True)
class EngineWiringEntry:
    module: str
    path: str  # repo-relative POSIX str
    status: str  # "WIRED_LIVE" | "PARTIALLY_WIRED_STUB" | "MODULAR_LIBRARY_CELL" | "DEAD_SHELFWARE"
    importers: tuple[str, ...]
    live_entrypoints: tuple[str, ...]
    stub_alarm_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "path": self.path,
            "status": self.status,
            "importers": list(self.importers),
            "live_entrypoints": list(self.live_entrypoints),
            "stub_alarm_count": self.stub_alarm_count,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False)


@dataclass(frozen=True)
class BoraxAuditReport:
    schema_version: str
    repo_name: str
    wiring_scorecard: tuple[EngineWiringEntry, ...]
    alarms: tuple[BoraxAlarm, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_name": self.repo_name,
            "wiring_scorecard": [entry.to_dict() for entry in self.wiring_scorecard],
            "alarms": [alarm.to_dict() for alarm in self.alarms],
            "summary": dict(self.summary),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False)


def _rel_posix(repo_root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_test_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if "tests" in parts or "test" in parts:
        return True
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py")


def _parse_python(
    path: Path,
    *,
    errors: list[dict[str, str]] | None = None,
    repo_root: Path | None = None,
) -> ast.Module | None:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        return ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError) as exc:
        if errors is not None:
            rel = _rel_posix(repo_root, path) if repo_root is not None else path.as_posix()
            errors.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
        return None


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


_SCRIPT_LOADER_NAMES: frozenset[str] = frozenset(
    {
        "_load_script_module",
        "load_plugin_script",
        "_dispatch_script_main",
    }
)
_FRACTALPUS_LOADER_NAMES: frozenset[str] = frozenset(
    {
        "_import_fractalpus_module",
    }
)
_KNOWN_LOADER_NAMES: frozenset[str] = (
    _SCRIPT_LOADER_NAMES | _FRACTALPUS_LOADER_NAMES | frozenset({"import_module"})
)
_ATTR_RESOLVER_NAMES: frozenset[str] = frozenset(
    {
        "_cli_attr",
        "_pt_attr",
        "_lazy_passthrough_attr",
        "getattr",
    }
)


def _extract_attr_resolved_name(call: ast.Call) -> str | None:
    """Return the constant attribute name from `_cli_attr('x', ...)` / `getattr(obj, 'x')`."""
    func = call.func
    resolver_name: str | None = None
    if isinstance(func, ast.Name):
        resolver_name = func.id
    elif isinstance(func, ast.Attribute):
        resolver_name = func.attr
    if resolver_name not in _ATTR_RESOLVER_NAMES:
        return None
    arg_idx = 1 if resolver_name == "getattr" else 0
    if len(call.args) <= arg_idx:
        return None
    arg = call.args[arg_idx]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value:
        return arg.value
    return None


def _resolve_loader_ref(expr: ast.AST, aliases: dict[str, str]) -> str | None:
    """Resolve a loader callable expression to a canonical loader name, if known."""
    if isinstance(expr, ast.Name):
        resolved = aliases.get(expr.id, expr.id)
        return resolved if resolved in _KNOWN_LOADER_NAMES else None
    if isinstance(expr, ast.Attribute):
        return expr.attr if expr.attr in _KNOWN_LOADER_NAMES else None
    if isinstance(expr, ast.Call):
        resolved = _extract_attr_resolved_name(expr)
        if resolved is not None and resolved in _KNOWN_LOADER_NAMES:
            return resolved
    return None


def _collect_loader_wrappers(tree: ast.Module) -> dict[str, str]:
    """Find top-level single-return wrappers forwarding their first arg to a known loader."""
    wrappers: dict[str, str] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef):
            continue
        pos_args = stmt.args.posonlyargs + stmt.args.args
        if len(pos_args) != 1 or len(stmt.body) != 1:
            continue
        body_stmt = stmt.body[0]
        if not isinstance(body_stmt, ast.Return) or not isinstance(body_stmt.value, ast.Call):
            continue
        ret_call = body_stmt.value
        if (
            len(ret_call.args) == 1
            and isinstance(ret_call.args[0], ast.Name)
            and ret_call.args[0].id == pos_args[0].arg
        ):
            target = _resolve_loader_ref(ret_call.func, wrappers)
            if target is not None:
                wrappers[stmt.name] = target
    return wrappers


def _collect_non_type_checking_imports(
    tree: ast.Module,
    current_module: str | None,
    *,
    is_package: bool = False,
) -> set[str]:
    """Collect imported module names, skipping `if TYPE_CHECKING:` blocks.

    Also traces dynamic loader calls using constant string module names:
    `_load_script_module`, `load_plugin_script`, `_dispatch_script_main`
    (resolved under `scripts.`), `_import_fractalpus_module` (resolved under
    `fractalpus.`), and `import_module`, including curried attr-resolver calls
    (e.g. `_pt_attr("_dispatch_script_main")("...")`), local alias bindings
    (e.g. `dispatch_script = _cli_attr("_dispatch_script_main", ...)`), and
    top-level single-return wrapper functions.
    """
    imports: set[str] = set()
    top_aliases = _collect_loader_wrappers(tree)

    def walk(node: ast.AST, aliases: dict[str, str]) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
            for stmt in node.orelse:
                walk(stmt, aliases)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_aliases = dict(aliases)
            for child in ast.iter_child_nodes(node):
                walk(child, fn_aliases)
            return
        if isinstance(node, ast.Assign):
            resolved = _resolve_loader_ref(node.value, aliases)
            if resolved is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliases[target.id] = resolved
            walk(node.value, aliases)
            return
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            resolved = _resolve_loader_ref(node.value, aliases)
            if resolved is not None and isinstance(node.target, ast.Name):
                aliases[node.target.id] = resolved
            walk(node.value, aliases)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
            return
        if isinstance(node, ast.ImportFrom):
            if node.level > 0 and current_module is not None:
                pkg_parts = (
                    current_module.split(".")
                    if is_package
                    else current_module.split(".")[:-1]
                )
                up = node.level - 1
                if up > 0:
                    pkg_parts = pkg_parts[:-up] if up <= len(pkg_parts) else []
                base = ".".join(pkg_parts)
                if node.module:
                    full = f"{base}.{node.module}" if base else node.module
                    imports.add(full)
                    for alias in node.names:
                        if alias.name != "*":
                            imports.add(f"{full}.{alias.name}")
                else:
                    for alias in node.names:
                        if alias.name != "*":
                            full = f"{base}.{alias.name}" if base else alias.name
                            imports.add(full)
            elif node.module:
                imports.add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        imports.add(f"{node.module}.{alias.name}")
            return
        if isinstance(node, ast.Call):
            loader_name = _resolve_loader_ref(node.func, aliases)
            if loader_name in _SCRIPT_LOADER_NAMES and node.args:
                first_arg = node.args[0]
                if (
                    isinstance(first_arg, ast.Constant)
                    and isinstance(first_arg.value, str)
                    and first_arg.value
                ):
                    imports.add(f"scripts.{first_arg.value}")
            elif loader_name in _FRACTALPUS_LOADER_NAMES and node.args:
                first_arg = node.args[0]
                if (
                    isinstance(first_arg, ast.Constant)
                    and isinstance(first_arg.value, str)
                    and first_arg.value
                    and not first_arg.value.startswith(".")
                    and all(part.isidentifier() for part in first_arg.value.split("."))
                ):
                    imports.add(f"fractalpus.{first_arg.value}")
            elif loader_name == "import_module" and node.args:
                first_arg = node.args[0]
                if (
                    isinstance(first_arg, ast.Constant)
                    and isinstance(first_arg.value, str)
                    and first_arg.value
                    and not first_arg.value.startswith(".")
                    and all(part.isidentifier() for part in first_arg.value.split("."))
                ):
                    imports.add(first_arg.value)
        for child in ast.iter_child_nodes(node):
            walk(child, aliases)

    walk(tree, dict(top_aliases))
    return imports


def _path_to_module_name(repo_root: Path, path: Path) -> str:
    rel = path.resolve().relative_to(repo_root.resolve()).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _discover_fractalpus_modules(repo_root: Path) -> dict[str, Path]:
    """Return mapping of dotted module name -> Path for production modules under fractalpus/."""
    pkg_dir = repo_root / "fractalpus"
    modules: dict[str, Path] = {}
    if not pkg_dir.is_dir():
        return modules
    for py_file in sorted(pkg_dir.rglob("*.py")):
        rel = _rel_posix(repo_root, py_file)
        if _is_test_path(rel):
            continue
        stem = py_file.stem
        if stem in EXCLUDED_MODULE_STEMS:
            continue
        mod_name = _path_to_module_name(repo_root, py_file)
        if mod_name:
            modules[mod_name] = py_file
    return modules


def _discover_excluded_bridge_modules(repo_root: Path) -> dict[str, Path]:
    """Return mapping of dotted module name -> Path for excluded bridge modules under fractalpus/."""
    pkg_dir = repo_root / "fractalpus"
    modules: dict[str, Path] = {}
    if not pkg_dir.is_dir():
        return modules
    for py_file in sorted(pkg_dir.rglob("*.py")):
        rel = _rel_posix(repo_root, py_file)
        if _is_test_path(rel):
            continue
        if py_file.stem not in EXCLUDED_MODULE_STEMS:
            continue
        mod_name = _path_to_module_name(repo_root, py_file)
        if mod_name:
            modules[mod_name] = py_file
    return modules


def _discover_script_modules(repo_root: Path) -> dict[str, Path]:
    """Return mapping of dotted module name (`scripts.<name>`) -> Path for scripts/*.py."""
    scripts_dir = repo_root / "scripts"
    modules: dict[str, Path] = {}
    if not scripts_dir.is_dir():
        return modules
    for py_file in sorted(scripts_dir.glob("*.py")):
        rel = _rel_posix(repo_root, py_file)
        if _is_test_path(rel):
            continue
        mod_name = _path_to_module_name(repo_root, py_file)
        if mod_name:
            modules[mod_name] = py_file
    return modules


def _extract_proxy_script_targets(tree: ast.Module) -> list[str]:
    """Extract `<name>` from `load_plugin_script("<name>", ...)` calls in a proxy shim."""
    targets: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_loader = (isinstance(func, ast.Name) and func.id == "load_plugin_script") or (
            isinstance(func, ast.Attribute) and func.attr == "load_plugin_script"
        )
        if not is_loader or not node.args:
            continue
        first_arg = node.args[0]
        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str) and first_arg.value:
            targets.append(first_arg.value)
    return targets


def _extract_hook_string_refs(tree: ast.Module, hook_stems: set[str]) -> set[str]:
    """Return hook stems referenced via AST string literals (filename, path, or stem)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        val = node.value.strip()
        if not val or any(ch.isspace() for ch in val):
            continue
        if val in hook_stems:
            found.add(val)
            continue
        if val.startswith("hooks."):
            stem = val[len("hooks.") :]
            if stem in hook_stems:
                found.add(stem)
                continue
        if val.endswith(".py"):
            base = val.replace("\\", "/").rsplit("/", 1)[-1]
            stem = base[:-3]
            if stem in hook_stems:
                found.add(stem)
    return found


def _discover_registered_hooks(repo_root: Path) -> tuple[list[Path], set[str]]:
    """Return (non-test hook files, stems registered in manifest or reachable from them/prod)."""
    hooks_dir = repo_root / "hooks"
    if not hooks_dir.is_dir():
        return [], set()

    manifest_paths: list[Path] = []
    for candidate in (
        repo_root / "hooks.json",
        repo_root / ".claude-plugin" / "hooks.json",
    ):
        if candidate.is_file():
            manifest_paths.append(candidate)

    manifest_text = ""
    for mp in manifest_paths:
        try:
            manifest_text += "\n" + mp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

    hook_files = [
        p
        for p in sorted(hooks_dir.glob("*.py"))
        if p.name != "__init__.py"
        and not p.name.startswith("_")
        and not p.name.startswith("test_")
    ]
    hook_by_stem: dict[str, Path] = {p.stem: p for p in hook_files}
    all_hook_stems: set[str] = set(hook_by_stem)

    # Seed registered hooks from manifest text
    registered: set[str] = set()
    for p in hook_files:
        if p.name in manifest_text or f"hooks/{p.name}" in manifest_text:
            registered.add(p.stem)

    # Also seed hooks referenced or imported by production modules under fractalpus/
    prod_pkg = repo_root / "fractalpus"
    if prod_pkg.is_dir():
        unregistered_stems = all_hook_stems - registered
        if unregistered_stems:
            for py_file in sorted(prod_pkg.rglob("*.py")):
                if py_file.name.startswith("test_"):
                    continue
                try:
                    raw_text = py_file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if not any(stem in raw_text for stem in unregistered_stems):
                    continue
                tree = _parse_python(py_file)
                if tree is None:
                    continue
                mod_name = _path_to_module_name(repo_root, py_file) or py_file.stem
                for imp in _collect_non_type_checking_imports(
                    tree,
                    mod_name,
                    is_package=py_file.name == "__init__.py",
                ):
                    if imp.startswith("hooks."):
                        last = imp.split(".")[-1]
                        if last in unregistered_stems:
                            registered.add(last)
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                        continue
                    val = node.value.strip().replace("\\", "/")
                    if not val or any(ch.isspace() for ch in val):
                        continue
                    if val.endswith(".py"):
                        stem = val.rsplit("/", 1)[-1][:-3]
                        if stem in unregistered_stems:
                            registered.add(stem)
                    elif val.startswith("hooks."):
                        stem = val[len("hooks.") :]
                        if stem in unregistered_stems:
                            registered.add(stem)
                unregistered_stems = all_hook_stems - registered
                if not unregistered_stems:
                    break

    # Transitively include sibling hooks imported or dynamically loaded by registered hooks
    queue: deque[str] = deque(sorted(registered))
    while queue:
        stem = queue.popleft()
        tree = _parse_python(hook_by_stem[stem])
        if tree is None:
            continue
        raw_imports = _collect_non_type_checking_imports(
            tree,
            f"hooks.{stem}",
            is_package=False,
        )
        for imp in raw_imports:
            last = imp.split(".")[-1]
            if last in hook_by_stem and last not in registered:
                registered.add(last)
                queue.append(last)
        for ref_stem in _extract_hook_string_refs(tree, all_hook_stems):
            if ref_stem not in registered:
                registered.add(ref_stem)
                queue.append(ref_stem)

    return hook_files, registered


def _parse_build_system_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib TOML fallback for [build-system] on Python < 3.11."""
    in_section = False
    section_lines: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            header = stripped.split("#", 1)[0].strip()
            in_section = header == "[build-system]"
            continue
        if in_section:
            section_lines.append(raw_line)

    if not section_lines:
        return {}

    def _strip_comment(line: str) -> str:
        in_quote: str | None = None
        escaped = False
        for idx, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quote == '"':
                escaped = True
                continue
            if in_quote is not None:
                if ch == in_quote:
                    in_quote = None
                continue
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                return line[:idx]
        return line

    def _unquote(token: str) -> str | None:
        token = token.strip()
        if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
            return token[1:-1]
        return None

    result: dict[str, Any] = {}
    i = 0
    while i < len(section_lines):
        cleaned = _strip_comment(section_lines[i]).strip()
        i += 1
        if not cleaned or "=" not in cleaned:
            continue
        key, val = cleaned.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key == "build-backend":
            parsed = _unquote(val)
            if parsed is not None:
                result["build-backend"] = parsed
        elif key == "backend-path":
            if not val.startswith("["):
                continue
            buf = val
            while "]" not in buf and i < len(section_lines):
                buf += " " + _strip_comment(section_lines[i]).strip()
                i += 1
            if "]" not in buf:
                continue
            inner = buf[1 : buf.index("]")].strip()
            paths: list[str] = []
            if inner:
                for item in inner.split(","):
                    item = item.strip()
                    if not item:
                        continue
                    parsed = _unquote(item)
                    if parsed is not None:
                        paths.append(parsed)
            result["backend-path"] = paths
    return result


def _discover_pep517_backend_entrypoints(repo_root: Path) -> list[Path]:
    """Return PEP 517 build-backend module files declared in pyproject.toml."""
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return []

    try:
        raw_bytes = pyproject.read_bytes()
    except OSError:
        return []

    build_system: Any
    if tomllib is not None:
        try:
            data = tomllib.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return []
        build_system = data.get("build-system") if isinstance(data, dict) else None
    else:
        try:
            build_system = _parse_build_system_fallback(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return []

    if not isinstance(build_system, dict):
        return []

    build_backend = build_system.get("build-backend")
    if not isinstance(build_backend, str) or not build_backend.strip():
        return []

    module_name = build_backend.split(":", 1)[0].strip()
    if not module_name or module_name.startswith("."):
        return []
    parts = module_name.split(".")
    if not all(part.isidentifier() for part in parts):
        return []

    raw_backend_paths = build_system.get("backend-path")
    resolved_root = repo_root.resolve()
    search_dirs: list[Path] = []
    if isinstance(raw_backend_paths, list) and raw_backend_paths:
        for entry in raw_backend_paths:
            if not isinstance(entry, str) or not entry.strip():
                continue
            try:
                base = (resolved_root / entry).resolve()
                base.relative_to(resolved_root)
            except (OSError, ValueError):
                continue
            if base.is_dir():
                search_dirs.append(base)
    else:
        search_dirs.append(resolved_root)

    entrypoints: list[Path] = []
    seen: set[Path] = set()
    for base in search_dirs:
        candidates = (
            base.joinpath(*parts).with_suffix(".py"),
            base.joinpath(*parts, "__init__.py"),
        )
        for cand in candidates:
            if not cand.is_file():
                continue
            try:
                resolved_cand = cand.resolve()
                rel = resolved_cand.relative_to(resolved_root).as_posix()
            except (OSError, ValueError):
                continue
            if _is_test_path(rel):
                continue
            if resolved_cand not in seen:
                seen.add(resolved_cand)
                entrypoints.append(resolved_cand)
    return entrypoints


def _discover_entrypoints(repo_root: Path) -> list[Path]:
    """Return real production entrypoint Python files."""
    entrypoints: list[Path] = []
    seen: set[Path] = set()

    def add(p: Path) -> None:
        if p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                entrypoints.append(p)

    add(repo_root / "scripts" / "fractalpus_cli.py")
    add(repo_root / "fractalpus" / "cli.py")

    for p in _discover_pep517_backend_entrypoints(repo_root):
        add(p)

    scripts_dir = repo_root / "scripts"
    if scripts_dir.is_dir():
        for p in sorted(scripts_dir.glob("org_bus*.py")):
            add(p)

    hook_files, registered_hooks = _discover_registered_hooks(repo_root)
    for p in hook_files:
        if p.stem in registered_hooks:
            rel = _rel_posix(repo_root, p)
            if not _is_test_path(rel):
                add(p)

    cockpit_dir = repo_root / "fractalpus" / "cockpit"
    if cockpit_dir.is_dir():
        for p in sorted(cockpit_dir.glob("*.py")):
            if p.stem != "__init__":
                rel = _rel_posix(repo_root, p)
                if not _is_test_path(rel):
                    add(p)

    # Self-registering drop-in cellular registries discovered dynamically at runtime
    # (all skip underscore-prefixed private helpers like __init__.py / _common.py).
    for cell_subdir in (
        "commands",
        "commands/cli_cells",
        "bus",
        "bus_cells",
        "organ_probes",
    ):
        cell_dir = repo_root / "fractalpus" / cell_subdir
        if cell_dir.is_dir() and (cell_dir / "__init__.py").is_file():
            for p in sorted(cell_dir.glob("*.py"), key=lambda path: path.name):
                if p.stem.startswith("_"):
                    continue
                rel = _rel_posix(repo_root, p)
                if not _is_test_path(rel):
                    add(p)

    # Self-registering guard cells discovered by hooks/fractal_topology_guard.py
    # via hooks.guards.discover_guards() (skips underscore helpers and self_test).
    if "fractal_topology_guard" in registered_hooks:
        guards_dir = repo_root / "hooks" / "guards"
        if guards_dir.is_dir() and (guards_dir / "__init__.py").is_file():
            for p in sorted(guards_dir.glob("*.py"), key=lambda path: path.name):
                if p.stem.startswith("_") or p.stem == "self_test":
                    continue
                rel = _rel_posix(repo_root, p)
                if not _is_test_path(rel):
                    add(p)

    return entrypoints


def _resolve_fractalpus_targets(
    raw_imports: set[str],
    known_modules: set[str],
) -> set[str]:
    targets: set[str] = set()
    for imp in raw_imports:
        if imp in known_modules:
            targets.add(imp)
            continue
        if f"scripts.{imp}" in known_modules:
            targets.add(f"scripts.{imp}")
            continue
        # Handle `from fractalpus.foo import Bar` -> `fractalpus.foo.Bar`
        parts = imp.split(".")
        while len(parts) > 1:
            parts.pop()
            candidate = ".".join(parts)
            if candidate in known_modules:
                targets.add(candidate)
                break
            if f"scripts.{candidate}" in known_modules:
                targets.add(f"scripts.{candidate}")
                break
    return targets


def _is_protocol_class(cls_node: ast.ClassDef) -> bool:
    for base in cls_node.bases:
        if isinstance(base, ast.Name) and base.id == "Protocol":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Protocol":
            return True
    return False


def _has_abstract_or_overload_decorator(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    for dec in fn_node.decorator_list:
        name = ""
        if isinstance(dec, ast.Name):
            name = dec.id
        elif isinstance(dec, ast.Attribute):
            name = dec.attr
        if name in ("abstractmethod", "overload"):
            return True
    return False


def _dict_has_stub_marker(node: ast.Dict) -> str | None:
    for k, v in zip(node.keys, node.values):
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            kl = k.value.lower()
            if kl == "escalated" and isinstance(v, ast.Constant) and v.value is True:
                return '"escalated": True'
            if kl in STUB_VALUE_MARKERS:
                return f'"{k.value}"'
        if isinstance(v, ast.Constant) and isinstance(v.value, str):
            vl = v.value.lower()
            if vl in STUB_VALUE_MARKERS or any(
                m in vl for m in ("not_implemented", "placeholder")
            ):
                return f'"{v.value}"'
    return None


def _check_python_stubs(
    repo_root: Path,
    py_file: Path,
    tree: ast.Module,
) -> list[BoraxAlarm]:
    alarms: list[BoraxAlarm] = []
    rel = _rel_posix(repo_root, py_file)

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.protocol_stack: list[bool] = []
            self.fn_stack: list[str] = []
            self.skip_fn_stack: list[bool] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.protocol_stack.append(_is_protocol_class(node))
            self.generic_visit(node)
            self.protocol_stack.pop()

        def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            in_protocol = bool(self.protocol_stack and self.protocol_stack[-1])
            skip = in_protocol or _has_abstract_or_overload_decorator(node)
            self.fn_stack.append(node.name)
            self.skip_fn_stack.append(skip)
            self.generic_visit(node)
            self.skip_fn_stack.pop()
            self.fn_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_fn(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_fn(node)

        def visit_Raise(self, node: ast.Raise) -> None:
            if self.skip_fn_stack and self.skip_fn_stack[-1]:
                return
            exc = node.exc
            if exc is None:
                return
            is_not_impl = False
            if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
                is_not_impl = True
            elif isinstance(exc, ast.Call):
                func = exc.func
                if isinstance(func, ast.Name) and func.id == "NotImplementedError":
                    is_not_impl = True
                elif (
                    isinstance(func, ast.Attribute)
                    and func.attr == "NotImplementedError"
                ):
                    is_not_impl = True
            if is_not_impl:
                sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                alarms.append(
                    BoraxAlarm(
                        alarm_class="STUB_HANDLER_IN_PROD",
                        severity="P0",
                        path=rel,
                        line=node.lineno,
                        symbol=sym,
                        message=(
                            f"Active non-abstract function `{sym}` raises "
                            "NotImplementedError in production code."
                        ),
                        remediation=(
                            "Implement the real production behavior or mark the "
                            "interface as ABC/@abstractmethod."
                        ),
                    )
                )

        def visit_Call(self, node: ast.Call) -> None:
            for kw in node.keywords:
                if kw.arg and (kw.arg == "handler" or kw.arg.endswith("_handler")):
                    val = kw.value
                    dict_node: ast.Dict | None = None
                    if isinstance(val, ast.Lambda) and isinstance(val.body, ast.Dict):
                        dict_node = val.body
                    elif isinstance(val, ast.Dict):
                        dict_node = val
                    if dict_node is not None:
                        marker = _dict_has_stub_marker(dict_node)
                        if marker is not None:
                            sym = self.fn_stack[-1] if self.fn_stack else kw.arg
                            alarms.append(
                                BoraxAlarm(
                                    alarm_class="STUB_HANDLER_IN_PROD",
                                    severity="P0",
                                    path=rel,
                                    line=kw.lineno,
                                    symbol=f"{sym}:{kw.arg}",
                                    message=(
                                        f"Keyword argument `{kw.arg}` passes a "
                                        f"stub/placeholder dict containing {marker}."
                                    ),
                                    remediation=(
                                        "Replace the placeholder handler with a real "
                                        "production implementation."
                                    ),
                                )
                            )
            self.generic_visit(node)

    Visitor().visit(tree)
    return alarms


def _strip_rust_comments_and_cfg_test(source: str) -> str:
    """Strip Rust // and /* */ comments and #[cfg(test)] mod blocks."""
    # Remove block comments
    text = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    # Remove line comments
    text = re.sub(r"//[^\n]*", "", text)

    # Remove #[cfg(test)] ... { balanced braces }
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if re.search(r"#\[\s*cfg\s*\(\s*test\s*\)\s*\]", lines[i]):
            # Skip until we find the opening brace and match its closing brace
            depth = 0
            started = False
            while i < n:
                ch_line = lines[i]
                for ch in ch_line:
                    if ch == "{":
                        depth += 1
                        started = True
                    elif ch == "}" and started:
                        depth -= 1
                out.append("\n")
                i += 1
                if started and depth == 0:
                    break
                if not started and ";" in ch_line:
                    break
            continue
        out.append(lines[i])
        i += 1
    return "".join(out)


def _check_rust_mock_only_traits(repo_root: Path) -> list[BoraxAlarm]:
    alarms: list[BoraxAlarm] = []
    rust_dir = repo_root / "crates" / "fractalpus-cul" / "src"
    if not rust_dir.is_dir():
        return alarms

    trait_defs: dict[str, tuple[str, int]] = {}
    trait_impls: dict[str, list[str]] = {}

    trait_re = re.compile(r"\b(?:pub(?:\([^)]*\))?\s+)?trait\s+(\w*Client)\b")
    impl_re = re.compile(r"\bimpl(?:<[^>]*>)?\s+(\w+)\s+for\s+(\w+)")

    for rs_file in sorted(rust_dir.rglob("*.rs")):
        try:
            raw = rs_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        cleaned = _strip_rust_comments_and_cfg_test(raw)
        rel = _rel_posix(repo_root, rs_file)

        for m in trait_re.finditer(cleaned):
            trait_name = m.group(1)
            line_no = cleaned.count("\n", 0, m.start()) + 1
            trait_defs.setdefault(trait_name, (rel, line_no))

        for m in impl_re.finditer(cleaned):
            trait_name = m.group(1)
            struct_name = m.group(2)
            trait_impls.setdefault(trait_name, []).append(struct_name)

    for trait_name, (rel, line_no) in sorted(trait_defs.items()):
        impls = trait_impls.get(trait_name, [])
        if not impls:
            continue
        non_mock = [s for s in impls if "mock" not in s.lower()]
        if not non_mock:
            alarms.append(
                BoraxAlarm(
                    alarm_class="STUB_HANDLER_IN_PROD",
                    severity="P0",
                    path=rel,
                    line=line_no,
                    symbol=trait_name,
                    message=(
                        f"Rust trait `{trait_name}` is implemented only by mock "
                        f"struct(s) ({', '.join(impls)}) in production code."
                    ),
                    remediation=(
                        f"Add a real non-mock `impl {trait_name} for <ProdStruct>` "
                        "implementation in production code."
                    ),
                )
            )
    return alarms


def _node_contains_synthetic_marker(node: ast.AST) -> str | None:
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            for marker in SYNTHETIC_FIXTURE_MARKERS:
                if marker in child.value:
                    return marker
        elif isinstance(child, ast.Name) and child.id in SYNTHETIC_FIXTURE_MARKERS:
            return child.id
    return None


def _node_has_provenance_guard(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in PROVENANCE_GUARD_NAMES:
            return True
        if isinstance(child, ast.Attribute) and child.attr in PROVENANCE_GUARD_NAMES:
            return True
        if isinstance(child, ast.keyword) and child.arg in PROVENANCE_GUARD_NAMES:
            if (
                child.arg == "evidence_class"
                and isinstance(child.value, ast.Constant)
                and isinstance(child.value.value, str)
                and child.value.value in NON_LIVE_EVIDENCE_CLASSES
            ):
                continue
            return True
    return False


def _call_non_live_evidence_class(call_node: ast.Call) -> str | None:
    for kw in call_node.keywords:
        if (
            kw.arg == "evidence_class"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
            and kw.value.value in NON_LIVE_EVIDENCE_CLASSES
        ):
            return kw.value.value
    return None


def _check_synthetic_theater(repo_root: Path) -> list[BoraxAlarm]:
    alarms: list[BoraxAlarm] = []
    candidates: list[Path] = []

    dogfood = repo_root / "fractalpus" / "self_host_dogfood.py"
    if dogfood.is_file():
        candidates.append(dogfood)

    for folder in (repo_root / "fractalpus", repo_root / "scripts"):
        if not folder.is_dir():
            continue
        for p in sorted(folder.rglob("*.py")):
            name = p.name.lower()
            if p == dogfood:
                continue
            if "dogfood" in name or "bench" in name:
                rel = _rel_posix(repo_root, p)
                if not _is_test_path(rel):
                    candidates.append(p)

    for py_file in candidates:
        tree = _parse_python(py_file)
        if tree is None:
            continue
        rel = _rel_posix(repo_root, py_file)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            marker = _node_contains_synthetic_marker(node)
            has_guard = _node_has_provenance_guard(node)
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                live_kw = None
                for kw in sub.keywords:
                    if kw.arg == "live_verified":
                        live_kw = kw
                        break
                if live_kw is None:
                    continue
                if isinstance(live_kw.value, ast.Constant) and live_kw.value.value in (
                    False,
                    None,
                ):
                    continue
                non_live_evidence = _call_non_live_evidence_class(sub)
                is_unconditional_true = (
                    isinstance(live_kw.value, ast.Constant)
                    and live_kw.value.value is True
                )
                if non_live_evidence is not None:
                    alarms.append(
                        BoraxAlarm(
                            alarm_class="SYNTHETIC_THEATER_LIVE_CLAIM",
                            severity="P0",
                            path=rel,
                            line=live_kw.lineno,
                            symbol=node.name,
                            message=(
                                f"Function `{node.name}` passes non-false `live_verified` "
                                f"with non-live `evidence_class={non_live_evidence!r}`."
                            ),
                            remediation=(
                                "Set `live_verified=False` for non-live evidence classes "
                                "or gate `live_verified` on verified live provenance."
                            ),
                        )
                    )
                elif marker is not None and (is_unconditional_true or not has_guard):
                    alarms.append(
                        BoraxAlarm(
                            alarm_class="SYNTHETIC_THEATER_LIVE_CLAIM",
                            severity="P0",
                            path=rel,
                            line=live_kw.lineno,
                            symbol=node.name,
                            message=(
                                f"Function `{node.name}` stamps `live_verified` "
                                f"alongside synthetic fixture marker `{marker}` "
                                "without provenance gating."
                            ),
                            remediation=(
                                "Gate `live_verified` on `evidence_class` or explicit "
                                "non-synthetic external/OS provenance."
                            ),
                        )
                    )
    return alarms


_HOOK_HELPER_COMMENT_RE = re.compile(
    r"^\s*#\s*fractalpus\s*:\s*hook-helper\b",
    re.MULTILINE | re.IGNORECASE,
)


def _is_explicit_hook_helper(path: Path) -> bool:
    """Return True when a script under hooks/ explicitly marks itself as a hook helper."""
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if _HOOK_HELPER_COMMENT_RE.search(source):
        return True
    try:
        tree = ast.parse(source, filename=str(path))
    except (SyntaxError, ValueError):
        return False
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(
                isinstance(target, ast.Name) and target.id == "FRACTALPUS_HOOK_HELPER"
                for target in node.targets
            ) and isinstance(node.value, ast.Constant) and node.value.value is True:
                return True
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "FRACTALPUS_HOOK_HELPER"
            and node.value is not None
            and isinstance(node.value, ast.Constant)
            and node.value.value is True
        ):
            return True
    return False


def _check_unregistered_hooks(repo_root: Path) -> list[BoraxAlarm]:
    alarms: list[BoraxAlarm] = []
    hook_files, registered = _discover_registered_hooks(repo_root)

    for p in hook_files:
        if p.stem not in registered and not _is_explicit_hook_helper(p):
            rel = _rel_posix(repo_root, p)
            alarms.append(
                BoraxAlarm(
                    alarm_class="HOOK_UNREGISTERED_IN_MANIFEST",
                    severity="P1",
                    path=rel,
                    line=1,
                    symbol=p.stem,
                    message=(
                        f"Hook script `{rel}` is not registered in hooks.json "
                        "and not imported by any registered hook."
                    ),
                    remediation=(
                        "Register this hook in `hooks.json` or remove the dead script."
                    ),
                )
            )
    return alarms


def _is_modular_library_cell(
    mod_path: Path,
    tree: ast.Module,
    mod_name: str,
    reachable: set[str],
    all_reachable: set[str],
) -> bool:
    """Return True if an unreachable production module under fractalpus/ is a modular library cell.

    A module qualifies when ANY of the following hold:
    - It defines a non-empty module-level `__all__` (list or tuple literal).
    - It has a live CLI / self-probe entrypoint (`if __name__ == "__main__":`).
    - It belongs to an active subpackage whose `__init__.py` or a sibling module
      is reachable (excluding the top-level `fractalpus` package itself).
    """
    _ = mod_path
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(stmt.value, (ast.List, ast.Tuple)) and len(stmt.value.elts) > 0:
                        return True
        elif isinstance(stmt, ast.AnnAssign):
            if (
                isinstance(stmt.target, ast.Name)
                and stmt.target.id == "__all__"
                and stmt.value is not None
                and isinstance(stmt.value, (ast.List, ast.Tuple))
                and len(stmt.value.elts) > 0
            ):
                return True
        elif isinstance(stmt, ast.If):
            test = stmt.test
            if (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and len(test.comparators) == 1
            ):
                left, right = test.left, test.comparators[0]
                is_name_main = (
                    isinstance(left, ast.Name)
                    and left.id == "__name__"
                    and isinstance(right, ast.Constant)
                    and right.value == "__main__"
                ) or (
                    isinstance(right, ast.Name)
                    and right.id == "__name__"
                    and isinstance(left, ast.Constant)
                    and left.value == "__main__"
                )
                if is_name_main:
                    return True

    if "." in mod_name:
        parent_pkg = mod_name.rsplit(".", 1)[0]
        if parent_pkg in all_reachable:
            return True
        if parent_pkg != "fractalpus":
            prefix = f"{parent_pkg}."
            for candidate in reachable | all_reachable:
                if candidate != mod_name and candidate.startswith(prefix):
                    return True

    return False


def run_borax_stub_audit(repo_root: Path) -> BoraxAuditReport:
    """Run the Borax anti-stub and wiring audit against `repo_root`."""
    raw_root = Path(repo_root)
    if not raw_root.exists():
        raise FileNotFoundError(f"Audit target does not exist: {raw_root}")
    if not raw_root.is_dir():
        raise NotADirectoryError(f"Audit target is not a directory: {raw_root}")
    root = raw_root.resolve()
    modules = _discover_fractalpus_modules(root)
    bridge_modules = _discover_excluded_bridge_modules(root)
    script_modules = _discover_script_modules(root)
    known_modules = set(modules.keys())
    all_traversal_modules = known_modules | set(bridge_modules.keys()) | set(script_modules.keys())
    entrypoints = _discover_entrypoints(root)
    hook_files, _ = _discover_registered_hooks(root)
    rust_dir = root / "crates" / "fractalpus-cul" / "src"
    rust_file_count = len(list(rust_dir.rglob("*.rs"))) if rust_dir.is_dir() else 0
    dogfood_exists = (root / "fractalpus" / "self_host_dogfood.py").is_file()
    if (
        not modules
        and not entrypoints
        and not hook_files
        and rust_file_count == 0
        and not dogfood_exists
    ):
        return BoraxAuditReport(
            schema_version=SCHEMA_VERSION,
            repo_name=root.name,
            wiring_scorecard=(),
            alarms=(),
            summary={
                "status": "skipped",
                "reason": "no_scannable_files",
                "total_modules": 0,
                "wired_live": 0,
                "partially_wired_stub": 0,
                "modular_library_cell": 0,
                "dead_shelfware": 0,
                "total_alarms": 0,
                "p0_count": 0,
                "p1_count": 0,
                "alarms_by_class": {},
            },
        )

    # Parse all production modules (and excluded bridge modules for BFS traversal) once
    parse_errors: list[dict[str, str]] = []
    module_trees: dict[str, ast.Module] = {}
    module_deps: dict[str, set[str]] = {}
    for mod_name, mod_path in {**bridge_modules, **script_modules, **modules}.items():
        tree = _parse_python(mod_path, errors=parse_errors, repo_root=root)
        if tree is None:
            module_deps[mod_name] = set()
            continue
        if mod_name in known_modules:
            module_trees[mod_name] = tree
        raw = _collect_non_type_checking_imports(
            tree,
            mod_name,
            is_package=(mod_path.stem == "__init__"),
        )
        module_deps[mod_name] = _resolve_fractalpus_targets(raw, all_traversal_modules)

    # Build reachability and importer maps from real production entrypoints
    importers_map: dict[str, set[str]] = {m: set() for m in known_modules}
    live_entrypoints_map: dict[str, set[str]] = {m: set() for m in known_modules}
    reachable: set[str] = set()
    all_reachable: set[str] = set()
    traversal_live_entrypoints: dict[str, set[str]] = {}

    for ep in entrypoints:
        ep_rel = _rel_posix(root, ep)
        tree = _parse_python(ep)
        if tree is None:
            continue
        ep_mod = _path_to_module_name(root, ep)
        raw = _collect_non_type_checking_imports(
            tree,
            ep_mod,
            is_package=(ep.stem == "__init__"),
        )
        direct_targets = _resolve_fractalpus_targets(raw, all_traversal_modules)

        if ep_mod in all_traversal_modules:
            all_reachable.add(ep_mod)
            traversal_live_entrypoints.setdefault(ep_mod, set()).add(ep_rel)
        if ep_mod in known_modules:
            reachable.add(ep_mod)
            live_entrypoints_map[ep_mod].add(ep_rel)

        queue: deque[str] = deque(sorted(direct_targets))
        visited_ep: set[str] = set(direct_targets)
        for t in direct_targets:
            if t in known_modules:
                importers_map[t].add(ep_rel)
        while queue:
            cur = queue.popleft()
            all_reachable.add(cur)
            traversal_live_entrypoints.setdefault(cur, set()).add(ep_rel)
            if cur in known_modules:
                reachable.add(cur)
                live_entrypoints_map[cur].add(ep_rel)
            for dep in sorted(module_deps.get(cur, set())):
                if dep in known_modules:
                    importers_map[dep].add(cur)
                if dep not in visited_ep:
                    visited_ep.add(dep)
                    queue.append(dep)

    # Follow load_plugin_script("<name>") in proxy shims to scripts/<name>.py
    entrypoint_rels = {_rel_posix(root, ep) for ep in entrypoints}
    for mod_name, tree in module_trees.items():
        if mod_name in reachable:
            continue
        for script_name in _extract_proxy_script_targets(tree):
            target_rel = f"scripts/{script_name}.py"
            target_mod = f"scripts.{script_name}"
            if target_rel in entrypoint_rels:
                reachable.add(mod_name)
                importers_map[mod_name].add(target_rel)
                live_entrypoints_map[mod_name].add(target_rel)
            elif target_mod in all_reachable:
                reachable.add(mod_name)
                importers_map[mod_name].add(target_rel)
                live_entrypoints_map[mod_name].update(
                    traversal_live_entrypoints.get(target_mod, set())
                )

    alarms: list[BoraxAlarm] = []

    # Alarm 2a: Python stub handlers & active NotImplementedError
    stub_counts_by_mod: dict[str, int] = {m: 0 for m in known_modules}
    for mod_name, tree in sorted(module_trees.items()):
        mod_alarms = _check_python_stubs(root, modules[mod_name], tree)
        stub_counts_by_mod[mod_name] = len(mod_alarms)
        alarms.extend(mod_alarms)

    # Also scan entrypoints outside fractalpus/ (e.g. scripts/, hooks/)
    for ep in entrypoints:
        ep_mod = _path_to_module_name(root, ep)
        if ep_mod in module_trees:
            continue
        tree = _parse_python(ep)
        if tree is not None:
            alarms.extend(_check_python_stubs(root, ep, tree))

    # Alarm 2b: Rust mock-only *Client traits
    alarms.extend(_check_rust_mock_only_traits(root))

    # Alarm 3: Synthetic theater live_verified claims
    alarms.extend(_check_synthetic_theater(root))

    # Alarm 4: Unregistered hooks
    alarms.extend(_check_unregistered_hooks(root))

    # Build wiring scorecard + Alarm 1 (DEAD_SHELFWARE_ENGINE)
    scorecard: list[EngineWiringEntry] = []
    for mod_name in sorted(known_modules):
        rel = _rel_posix(root, modules[mod_name])
        stem = modules[mod_name].stem
        stub_count = stub_counts_by_mod.get(mod_name, 0)
        is_reachable = mod_name in reachable

        if not is_reachable:
            mod_tree = module_trees.get(mod_name)
            if (
                rel.startswith("fractalpus/")
                and stub_count == 0
                and mod_tree is not None
                and _is_modular_library_cell(
                    modules[mod_name],
                    mod_tree,
                    mod_name,
                    reachable,
                    all_reachable,
                )
            ):
                status = "MODULAR_LIBRARY_CELL"
            else:
                status = "DEAD_SHELFWARE"
                if stem != "cli":
                    severity = "P0" if stem in CORE_COMPOUNDING_ENGINES else "P1"
                    alarms.append(
                        BoraxAlarm(
                            alarm_class="DEAD_SHELFWARE_ENGINE",
                            severity=severity,
                            path=rel,
                            line=1,
                            symbol=mod_name,
                            message=(
                                f"Production module `{mod_name}` has 0 reachability "
                                "from real production entrypoints."
                            ),
                            remediation=(
                                "Wire this module into a live production entrypoint "
                                "or remove dead shelfware."
                            ),
                        )
                    )
        elif stub_count > 0:
            status = "PARTIALLY_WIRED_STUB"
        else:
            status = "WIRED_LIVE"

        scorecard.append(
            EngineWiringEntry(
                module=mod_name,
                path=rel,
                status=status,
                importers=tuple(sorted(importers_map[mod_name])),
                live_entrypoints=tuple(sorted(live_entrypoints_map[mod_name])),
                stub_alarm_count=stub_count,
            )
        )

    p0_count = sum(1 for a in alarms if a.severity == "P0")
    p1_count = sum(1 for a in alarms if a.severity == "P1")
    by_class: dict[str, int] = {}
    for a in alarms:
        by_class[a.alarm_class] = by_class.get(a.alarm_class, 0) + 1

    summary: dict[str, Any] = {
        "total_modules": len(scorecard),
        "wired_live": sum(1 for e in scorecard if e.status == "WIRED_LIVE"),
        "partially_wired_stub": sum(
            1 for e in scorecard if e.status == "PARTIALLY_WIRED_STUB"
        ),
        "modular_library_cell": sum(
            1 for e in scorecard if e.status == "MODULAR_LIBRARY_CELL"
        ),
        "dead_shelfware": sum(1 for e in scorecard if e.status == "DEAD_SHELFWARE"),
        "total_alarms": len(alarms),
        "p0_count": p0_count,
        "p1_count": p1_count,
        "alarms_by_class": by_class,
        "parse_error_count": len(parse_errors),
        "parse_errors": parse_errors,
    }

    return BoraxAuditReport(
        schema_version=SCHEMA_VERSION,
        repo_name=root.name,
        wiring_scorecard=tuple(scorecard),
        alarms=tuple(alarms),
        summary=summary,
    )


def _format_human_report(report: BoraxAuditReport) -> str:
    s = report.summary
    lines = [
        f"Borax Stub Audit ({report.repo_name}, schema v{report.schema_version})",
        (
            f"Modules: {s['total_modules']} "
            f"(WIRED_LIVE={s['wired_live']}, "
            f"PARTIALLY_WIRED_STUB={s['partially_wired_stub']}, "
            f"MODULAR_LIBRARY_CELL={s['modular_library_cell']}, "
            f"DEAD_SHELFWARE={s['dead_shelfware']})"
        ),
        (
            f"Alarms: {s['total_alarms']} "
            f"(P0={s['p0_count']}, P1={s['p1_count']})"
        ),
    ]
    if report.alarms:
        lines.append("")
        for a in report.alarms:
            lines.append(
                f"  [{a.severity}] {a.alarm_class} {a.path}:{a.line} "
                f"({a.symbol}) - {a.message}"
            )
    return "\n".join(lines)


def _summary_payload(report: BoraxAuditReport) -> dict[str, Any]:
    by_path: dict[str, int] = {}
    for a in report.alarms:
        by_path[a.path] = by_path.get(a.path, 0) + 1
    return {
        "schema_version": report.schema_version,
        "repo_name": report.repo_name,
        "summary": report.summary,
        "affected_files": dict(sorted(by_path.items())),
    }


def _format_summary_report(report: BoraxAuditReport) -> str:
    s = report.summary
    lines = [
        f"Borax Stub Audit Summary ({report.repo_name}, schema v{report.schema_version})",
        (
            f"Modules: {s['total_modules']} "
            f"(WIRED_LIVE={s['wired_live']}, "
            f"PARTIALLY_WIRED_STUB={s['partially_wired_stub']}, "
            f"MODULAR_LIBRARY_CELL={s['modular_library_cell']}, "
            f"DEAD_SHELFWARE={s['dead_shelfware']})"
        ),
        (
            f"Alarms: {s['total_alarms']} "
            f"(P0={s['p0_count']}, P1={s['p1_count']})"
        ),
    ]
    by_class = s.get("alarms_by_class") or {}
    if by_class:
        lines.append("Categories:")
        for cls_name in sorted(by_class):
            lines.append(f"  {cls_name}: {by_class[cls_name]}")
        by_path: dict[str, int] = {}
        for a in report.alarms:
            by_path[a.path] = by_path.get(a.path, 0) + 1
        lines.append(f"Affected files ({len(by_path)}):")
        for path in sorted(by_path):
            lines.append(f"  {path}: {by_path[path]}")
    else:
        lines.append("Categories: none")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Borax anti-stub and compounding-engine wiring audit."
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root to audit (default: '.').",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full report as JSON.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit a compact summary with counts per category, skipping clean files.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any P0 or P1 alarm exists.",
    )
    parser.add_argument(
        "--fail-on-p0",
        action="store_true",
        help="Exit 1 if any P0 alarm exists.",
    )
    args = parser.parse_args(argv)

    try:
        report = run_borax_stub_audit(Path(args.repo_root))
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        print(f"borax_stub_audit: error: {exc}", file=sys.stderr)
        return 2
    if args.strict and report.summary.get("reason") == "no_scannable_files":
        print(
            f"borax_stub_audit: error: Audit target yielded zero scannable files: {args.repo_root}",
            file=sys.stderr,
        )
        return 2
    if args.json and args.summary:
        emit_summary(_summary_payload(report))
    elif args.json:
        print(report.to_json())
    elif args.summary:
        print(_format_summary_report(report))
    else:
        print(_format_human_report(report))

    p0 = report.summary["p0_count"]
    p1 = report.summary["p1_count"]
    parse_error_count = report.summary.get("parse_error_count", 0)
    if args.fail_on_p0 and p0 > 0:
        return 1
    if args.strict and (p0 > 0 or p1 > 0 or parse_error_count > 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
