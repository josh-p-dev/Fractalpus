"""Self-updating Living Architecture Map generator (pure Python 3.10+ stdlib).

Statically inspects any repository without executing project code, extracts
multi-language structural topology (Python, TypeScript/JavaScript, Rust, Go,
Blood, and GitHub Actions CI workflows), computes a deterministic SHA-256
structural fingerprint with zero timestamps or machine-local paths, and
renders/validates ``.ops/LIVING_ARCHITECTURE.md`` with a valid Mermaid diagram.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import posixpath
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_ARCH_MAP_REL: str = ".ops/LIVING_ARCHITECTURE.md"

_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".worktrees",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "target",
        "dist",
        "build",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

_JS_TS_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_JS_TS_EXT_SET: frozenset[str] = frozenset(_JS_TS_EXTS)
_TS_EXTS: frozenset[str] = frozenset({".ts", ".tsx"})

_FINGERPRINT_RE = re.compile(r"<!--\s*arch-fingerprint:\s*([0-9a-f]{64})\s*-->")

_JS_FROM_IMPORT_RE = re.compile(
    r"""\b(?:import|export)\b[^;'"`]*?\bfrom\s*['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_JS_SIDE_EFFECT_IMPORT_RE = re.compile(
    r"""^\s*import\s*['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_JS_DYNAMIC_IMPORT_RE = re.compile(
    r"""\bimport\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)
_JS_REQUIRE_RE = re.compile(
    r"""\brequire\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)

_RUST_MOD_RE = re.compile(r"""^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;""", re.MULTILINE)
_RUST_TEST_ATTR_RE = re.compile(r"""#\s*\[\s*(?:tokio::|async_std::|actix_rt::)?test\s*\]|#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]""")
_CARGO_NAME_RE = re.compile(r"""^\s*name\s*=\s*["']([^"']+)["']""", re.MULTILINE)

_GO_MODULE_RE = re.compile(r"""^\s*module\s+(\S+)""", re.MULTILINE)
_GO_PACKAGE_RE = re.compile(r"""^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)""", re.MULTILINE)
_GO_FUNC_MAIN_RE = re.compile(r"""^\s*func\s+main\s*\(""", re.MULTILINE)
_GO_IMPORT_SINGLE_RE = re.compile(r"""^\s*import\s+(?:[A-Za-z_.]+\s+)?"([^"]+)"\s*$""", re.MULTILINE)
_GO_IMPORT_BLOCK_RE = re.compile(r"""^\s*import\s*\((.*?)\)""", re.MULTILINE | re.DOTALL)
_GO_IMPORT_LINE_RE = re.compile(r"""^\s*(?:[A-Za-z_.]+\s+)?"([^"]+)"\s*$""", re.MULTILINE)

_BLOOD_MANIFEST_NAME_RE = re.compile(
    r"""^\s*(?:name\s*=\s*["']([^"']+)["']|package\s+["']?([A-Za-z_][A-Za-z0-9_.-]*)["']?)""",
    re.MULTILINE,
)
_BLOOD_IMPORT_RE = re.compile(
    r"""^\s*(import|use)\s+["']?([A-Za-z0-9_./:-]+)["']?""",
    re.MULTILINE,
)

STALE_TEMPLATE_MARKERS: tuple[str, ...] = (
    "TODO:",
    "FIXME: template",
    "PLACEHOLDER",
    "<repo-name>",
    "your-project-here",
    "{{repo_name}}",
    "Error: no test specified",
)

_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_KNOWN_PATH_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".blood",
        ".toml",
        ".json",
        ".yml",
        ".yaml",
        ".md",
        ".txt",
        ".sh",
        ".ps1",
        ".cfg",
        ".ini",
    }
)

_MAX_MERMAID_MODULE_NODES = 40
_MAX_MERMAID_EDGES = 80
_MAX_TABLE_ROWS = 200
_NODE_ID_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_]")


@dataclass(frozen=True)
class ModuleInfo:
    """Discovered source module metadata (path always POSIX-relative)."""

    path: str
    language: str
    package: str
    symbols: tuple[str, ...] = ()
    is_entrypoint: bool = False
    is_test: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "language": self.language,
            "package": self.package,
            "symbols": list(self.symbols),
            "is_entrypoint": self.is_entrypoint,
            "is_test": self.is_test,
        }


@dataclass(frozen=True)
class DependencyEdge:
    """Internal dependency edge between two discovered local modules."""

    source: str
    target: str
    kind: str = "import"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class ArchitectureMap:
    """Canonical, timestamp-free structural snapshot of a repository."""

    repo_name: str
    languages: tuple[str, ...]
    packages: tuple[str, ...]
    modules: tuple[ModuleInfo, ...]
    edges: tuple[DependencyEdge, ...]
    entrypoints: tuple[str, ...]
    tests: tuple[str, ...]
    ci_workflows: tuple[str, ...]
    fingerprint: str
    build_commands: tuple[str, ...] = ()
    test_commands: tuple[str, ...] = ()
    boundaries: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo_name,
            "languages": list(self.languages),
            "packages": list(self.packages),
            "modules": [m.to_dict() for m in self.modules],
            "edges": [e.to_dict() for e in self.edges],
            "entrypoints": list(self.entrypoints),
            "tests": list(self.tests),
            "ci_workflows": list(self.ci_workflows),
            "fingerprint": self.fingerprint,
            "build_commands": list(self.build_commands),
            "test_commands": list(self.test_commands),
            "boundaries": list(self.boundaries),
        }


@dataclass(frozen=True)
class ArchitectureWriteResult:
    """Result returned by :func:`write_living_architecture_map`."""

    output_path: str
    fingerprint: str
    changed: bool
    module_count: int
    edge_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "fingerprint": self.fingerprint,
            "changed": self.changed,
            "module_count": self.module_count,
            "edge_count": self.edge_count,
        }


@dataclass(frozen=True)
class ArchitectureCheckResult:
    """Result returned by :func:`check_living_architecture_map`."""

    up_to_date: bool
    missing: bool
    expected_fingerprint: str
    actual_fingerprint: str | None
    changed_summary: str
    output_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "up_to_date": self.up_to_date,
            "missing": self.missing,
            "expected_fingerprint": self.expected_fingerprint,
            "actual_fingerprint": self.actual_fingerprint,
            "changed_summary": self.changed_summary,
            "output_path": self.output_path,
        }


def _safe_read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _is_under_dir(rel_posix: str, dir_name: str) -> bool:
    parts = rel_posix.split("/")
    return dir_name in parts[:-1]


def _dir_of(rel_posix: str) -> str:
    parent = posixpath.dirname(rel_posix)
    return parent if parent else "."


def _walk_repo_files(root: Path) -> list[str]:
    """Return sorted POSIX-relative file paths excluding ignored directories."""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIRS)
        rel_dir = os.path.relpath(dirpath, root)
        for name in sorted(filenames):
            rel = name if rel_dir == "." else os.path.join(rel_dir, name)
            files.append(rel.replace(os.sep, "/"))
    files.sort()
    return files


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    return (
        (isinstance(left, ast.Name) and left.id == "__name__" and isinstance(right, ast.Constant) and right.value == "__main__")
        or (isinstance(right, ast.Name) and right.id == "__name__" and isinstance(left, ast.Constant) and left.value == "__main__")
    )


def _py_module_name(rel_posix: str) -> str:
    if rel_posix.endswith("/__init__.py"):
        return rel_posix[: -len("/__init__.py")].replace("/", ".")
    if rel_posix == "__init__.py":
        return ""
    if rel_posix.endswith(".py"):
        return rel_posix[:-3].replace("/", ".")
    return rel_posix.replace("/", ".")


def _py_package_name(rel_posix: str) -> str:
    parent = _dir_of(rel_posix)
    if parent == ".":
        return "(root)"
    return parent.replace("/", ".")


def _resolve_py_target(name: str, py_index: dict[str, str]) -> str | None:
    if name in py_index:
        return py_index[name]
    parts = name.split(".")
    for i in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in py_index:
            return py_index[prefix]
    return None


_PY_TOP_LEVEL_DEF_RE = re.compile(
    r"^(?:async[ \t]+def|def)[ \t]+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)
_PY_TOP_LEVEL_CLASS_RE = re.compile(
    r"^class[ \t]+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)
_PY_MAIN_GUARD_RE = re.compile(
    r"""^if[ \t]+(?:__name__[ \t]*==[ \t]*['"]__main__['"]|['"]__main__['"][ \t]*==[ \t]*__name__)[ \t]*:""",
    re.MULTILINE,
)
_PY_IMPORT_RE = re.compile(
    r"^[ \t]*import[ \t]+([^\n#;]+)",
    re.MULTILINE,
)
_PY_FROM_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.+[A-Za-z0-9_.]*|[A-Za-z_][A-Za-z0-9_.]*)[ \t]+import[ \t]+(?:\(([^)]*)\)|([^\n#;]+))",
    re.MULTILINE,
)


_PY_SCAN_MEM_CACHE: dict[tuple[str, int, int], tuple[tuple[str, ...], bool, tuple[tuple[str, str], ...]]] = {}


def _extract_py_names(raw: str) -> list[str]:
    names: list[str] = []
    for part in raw.split(","):
        cleaned = part.split("#", 1)[0].strip()
        if not cleaned or cleaned == "\\":
            continue
        tok = cleaned.split()[0].strip()
        if tok:
            names.append(tok)
    return names


def _parse_py_file_fast(
    full_path: Path,
    *,
    is_test: bool = False,
) -> tuple[tuple[str, ...], bool, tuple[tuple[str, str], ...]]:
    """Fast single-pass line scanner for Python symbols, entrypoints, and imports.

    Returns ``(symbols, is_entrypoint, raw_imports)`` where ``raw_imports`` is a
    tuple of ``("import", rhs)`` or ``("from", "<mod_spec>|<names_csv>")`` pairs,
    cached by ``(path, mtime_ns, size)``.
    """
    try:
        st = full_path.stat()
        cache_key = (str(full_path), st.st_mtime_ns, st.st_size)
    except OSError:
        cache_key = None

    if cache_key is not None:
        cached = _PY_SCAN_MEM_CACHE.get(cache_key)
        if cached is not None:
            return cached

    source_text = _safe_read_text(full_path)
    if source_text is None:
        return (), False, ()

    symbols: set[str] = set()
    is_entrypoint = False
    raw_imports: list[tuple[str, str]] = []

    lines = source_text.splitlines()
    n_lines = len(lines)
    i = 0
    while i < n_lines:
        line = lines[i]
        i += 1
        if not line:
            continue
        first = line[0]
        if first != " " and first != "\t":
            # Top-level construct (column 0)
            if first == "d" and line.startswith("def "):
                rest = line[4:].lstrip()
                name = rest.split("(", 1)[0].split(":", 1)[0].strip()
                if name and name.isidentifier():
                    symbols.add(name)
                    if name == "main":
                        is_entrypoint = True
                continue
            if first == "a" and line.startswith("async def "):
                rest = line[10:].lstrip()
                name = rest.split("(", 1)[0].split(":", 1)[0].strip()
                if name and name.isidentifier():
                    symbols.add(name)
                    if name == "main":
                        is_entrypoint = True
                continue
            if first == "c" and line.startswith("class "):
                rest = line[6:].lstrip()
                name = rest.split("(", 1)[0].split(":", 1)[0].strip()
                if name and name.isidentifier():
                    symbols.add(name)
                continue
            if first == "i" and not is_entrypoint and "__main__" in line and _PY_MAIN_GUARD_RE.match(line):
                is_entrypoint = True
                continue
        elif is_test:
            # Skip indented test-body walks when building module architecture edges
            continue

        stripped = line.lstrip(" \t")
        if not stripped or stripped[0] == "#":
            continue
        if stripped.startswith("import "):
            rhs = stripped[7:].split("#", 1)[0].split(";", 1)[0].strip()
            if rhs:
                raw_imports.append(("import", rhs))
        elif stripped.startswith("from "):
            rest = stripped[5:].strip()
            idx = rest.find(" import ")
            if idx <= 0:
                continue
            mod_spec = rest[:idx].strip()
            rhs = rest[idx + 8 :].split("#", 1)[0].strip()
            if rhs.startswith("("):
                buf = [rhs[1:]]
                while ")" not in buf[-1] and i < n_lines:
                    buf.append(lines[i].split("#", 1)[0])
                    i += 1
                joined = " ".join(buf)
                rhs = joined.split(")", 1)[0]
            else:
                rhs = rhs.split(";", 1)[0]
            if mod_spec and rhs:
                raw_imports.append(("from", f"{mod_spec}|{rhs}"))

    result = (tuple(sorted(symbols)), is_entrypoint, tuple(raw_imports))
    if cache_key is not None:
        _PY_SCAN_MEM_CACHE[cache_key] = result
    return result


def _scan_single_python_file(
    root: Path,
    rel: str,
    py_index: dict[str, str],
) -> tuple[ModuleInfo, list[tuple[str, str, str]], str | None]:
    pkg = _py_package_name(rel)
    base_name = posixpath.basename(rel)
    is_test = (
        base_name.startswith("test_")
        or base_name.endswith("_test.py")
        or _is_under_dir(rel, "tests")
    )
    symbols, is_entrypoint, raw_imports = _parse_py_file_fast(root / rel, is_test=is_test)
    file_edges: list[tuple[str, str, str]] = []

    for kind, payload in raw_imports:
        if kind == "import":
            for alias_name in _extract_py_names(payload):
                target = _resolve_py_target(alias_name, py_index)
                if target and target != rel:
                    file_edges.append((rel, target, "import"))
        else:
            mod_spec, raw_names = payload.split("|", 1)
            names = _extract_py_names(raw_names)
            stripped = mod_spec.lstrip(".")
            level = len(mod_spec) - len(stripped)
            module = stripped or None
            if level > 0:
                parent = _dir_of(rel)
                base_parts: list[str] = [] if parent == "." else parent.split("/")
                up = level - 1
                if up > 0:
                    if up <= len(base_parts):
                        base_parts = base_parts[: len(base_parts) - up]
                    else:
                        base_parts = []
                if module:
                    base_parts.extend(module.split("."))
                base_name_mod = ".".join(base_parts)
                matched = False
                for alias_name in names:
                    if alias_name == "*":
                        continue
                    cand = f"{base_name_mod}.{alias_name}" if base_name_mod else alias_name
                    target = py_index.get(cand)
                    if target and target != rel:
                        file_edges.append((rel, target, "from_import"))
                        matched = True
                if not matched and base_name_mod:
                    target = _resolve_py_target(base_name_mod, py_index)
                    if target and target != rel:
                        file_edges.append((rel, target, "from_import"))
            elif module:
                matched = False
                for alias_name in names:
                    if alias_name == "*":
                        continue
                    cand = f"{module}.{alias_name}"
                    target = py_index.get(cand)
                    if target and target != rel:
                        file_edges.append((rel, target, "from_import"))
                        matched = True
                if not matched:
                    target = _resolve_py_target(module, py_index)
                    if target and target != rel:
                        file_edges.append((rel, target, "from_import"))

    init_pkg = pkg if rel.endswith("/__init__.py") else None
    mod_info = ModuleInfo(
        path=rel,
        language="python",
        package=pkg,
        symbols=symbols,
        is_entrypoint=is_entrypoint,
        is_test=is_test,
    )
    return mod_info, file_edges, init_pkg


def _analyze_python_files(
    root: Path,
    py_files: list[str],
    packages: set[str],
    modules: list[ModuleInfo],
    edges: set[tuple[str, str, str]],
) -> None:
    if not py_files:
        return

    py_index: dict[str, str] = {}
    for rel in py_files:
        mod_name = _py_module_name(rel)
        if mod_name:
            py_index[mod_name] = rel
            if mod_name.startswith("src.") and len(mod_name) > 4:
                py_index.setdefault(mod_name[4:], rel)
        if rel.endswith("/__init__.py"):
            packages.add(_py_package_name(rel))

    if len(py_files) > 1:
        workers = min(len(py_files), max(2, (os.cpu_count() or 4) * 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda r: _scan_single_python_file(root, r, py_index), py_files))
    else:
        results = [_scan_single_python_file(root, r, py_index) for r in py_files]

    for mod_info, file_edges, init_pkg in results:
        if init_pkg is not None:
            packages.add(init_pkg)
        modules.append(mod_info)
        if file_edges:
            edges.update(file_edges)


def _collect_py_import_from(
    source_rel: str,
    node: ast.ImportFrom,
    py_index: dict[str, str],
    edges: set[tuple[str, str, str]],
) -> None:
    if node.level > 0:
        parent = _dir_of(source_rel)
        base_parts: list[str] = [] if parent == "." else parent.split("/")
        up = node.level - 1
        if up > 0:
            if up <= len(base_parts):
                base_parts = base_parts[: len(base_parts) - up]
            else:
                base_parts = []
        if node.module:
            base_parts.extend(node.module.split("."))
        base_name = ".".join(base_parts)
        matched = False
        for alias in node.names:
            if alias.name == "*":
                continue
            cand = f"{base_name}.{alias.name}" if base_name else alias.name
            target = py_index.get(cand)
            if target and target != source_rel:
                edges.add((source_rel, target, "from_import"))
                matched = True
        if not matched and base_name:
            target = _resolve_py_target(base_name, py_index)
            if target and target != source_rel:
                edges.add((source_rel, target, "from_import"))
    elif node.module:
        matched = False
        for alias in node.names:
            if alias.name == "*":
                continue
            cand = f"{node.module}.{alias.name}"
            target = py_index.get(cand)
            if target and target != source_rel:
                edges.add((source_rel, target, "from_import"))
                matched = True
        if not matched:
            target = _resolve_py_target(node.module, py_index)
            if target and target != source_rel:
                edges.add((source_rel, target, "from_import"))


def _resolve_js_ts_specifier(
    source_rel: str,
    spec: str,
    known_files: set[str],
) -> str | None:
    if not spec.startswith("."):
        return None
    source_dir = _dir_of(source_rel)
    joined = posixpath.normpath(posixpath.join(source_dir, spec))
    if joined.startswith("../"):
        return None

    candidates: list[str] = [joined]
    _, ext = posixpath.splitext(joined)
    if ext in {".js", ".jsx", ".mjs", ".cjs"}:
        stem = joined[: -len(ext)]
        for ts_ext in (".ts", ".tsx", ".mts", ".cts"):
            candidates.append(stem + ts_ext)
    if not ext:
        for try_ext in _JS_TS_EXTS:
            candidates.append(joined + try_ext)
        for try_ext in _JS_TS_EXTS:
            candidates.append(posixpath.join(joined, "index" + try_ext))
    else:
        for try_ext in _JS_TS_EXTS:
            candidates.append(posixpath.join(joined, "index" + try_ext))

    for cand in candidates:
        if cand in known_files:
            return cand
    return None


def _analyze_js_ts_files(
    root: Path,
    all_files: list[str],
    js_ts_files: list[str],
    packages: set[str],
    modules: list[ModuleInfo],
    edges: set[tuple[str, str, str]],
) -> None:
    pkg_json_files = [f for f in all_files if posixpath.basename(f) == "package.json"]
    if not js_ts_files and not pkg_json_files:
        return

    known_js_ts = set(js_ts_files)
    entrypoints_from_manifest: set[str] = set()

    for pj in pkg_json_files:
        pj_dir = _dir_of(pj)
        text = _safe_read_text(root / pj)
        if not text:
            continue
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pkg_name = data.get("name")
        if isinstance(pkg_name, str) and pkg_name.strip():
            packages.add(pkg_name.strip())
        else:
            packages.add(pj_dir if pj_dir != "." else "(root)")

        for key in ("main", "module"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                norm = posixpath.normpath(posixpath.join(pj_dir, val.strip()))
                entrypoints_from_manifest.add(norm)
                resolved = _resolve_js_ts_specifier(pj, val.strip() if val.startswith(".") else f"./{val.strip()}", known_js_ts)
                if resolved:
                    entrypoints_from_manifest.add(resolved)

        bin_field = data.get("bin")
        if isinstance(bin_field, str) and bin_field.strip():
            norm = posixpath.normpath(posixpath.join(pj_dir, bin_field.strip()))
            entrypoints_from_manifest.add(norm)
        elif isinstance(bin_field, dict):
            for val in bin_field.values():
                if isinstance(val, str) and val.strip():
                    norm = posixpath.normpath(posixpath.join(pj_dir, val.strip()))
                    entrypoints_from_manifest.add(norm)

    for rel in js_ts_files:
        _, ext = posixpath.splitext(rel)
        language = "typescript" if ext in _TS_EXTS else "javascript"
        base_name = posixpath.basename(rel)
        stem, _ = posixpath.splitext(base_name)
        pkg = _dir_of(rel)
        is_test = (
            ".test." in base_name
            or ".spec." in base_name
            or _is_under_dir(rel, "__tests__")
        )
        is_entrypoint = rel in entrypoints_from_manifest or (
            stem == "index" and pkg in {".", "src"} and not is_test
        )

        text = _safe_read_text(root / rel)
        if text is not None:
            for pattern, kind in (
                (_JS_FROM_IMPORT_RE, "import"),
                (_JS_SIDE_EFFECT_IMPORT_RE, "import"),
                (_JS_DYNAMIC_IMPORT_RE, "import"),
                (_JS_REQUIRE_RE, "require"),
            ):
                for match in pattern.finditer(text):
                    target = _resolve_js_ts_specifier(rel, match.group(1), known_js_ts)
                    if target and target != rel:
                        edges.add((rel, target, kind))

        modules.append(
            ModuleInfo(
                path=rel,
                language=language,
                package=pkg,
                symbols=(),
                is_entrypoint=is_entrypoint,
                is_test=is_test,
            )
        )


def _analyze_rust_files(
    root: Path,
    all_files: list[str],
    rs_files: list[str],
    packages: set[str],
    modules: list[ModuleInfo],
    edges: set[tuple[str, str, str]],
) -> None:
    cargo_files = [f for f in all_files if posixpath.basename(f) == "Cargo.toml"]
    if not rs_files and not cargo_files:
        return

    known_rs = set(rs_files)

    for cf in cargo_files:
        text = _safe_read_text(root / cf)
        crate_name = ""
        if text:
            m = _CARGO_NAME_RE.search(text)
            if m:
                crate_name = m.group(1)
        if crate_name:
            packages.add(crate_name)
        else:
            cf_dir = _dir_of(cf)
            packages.add(cf_dir if cf_dir != "." else "(root)")

    for rel in rs_files:
        base_name = posixpath.basename(rel)
        parent = _dir_of(rel)
        is_entrypoint = rel.endswith("src/main.rs") or rel == "main.rs"
        text = _safe_read_text(root / rel)
        has_test_attr = bool(text and _RUST_TEST_ATTR_RE.search(text))
        is_test = _is_under_dir(rel, "tests") or has_test_attr

        if text is not None:
            for m in _RUST_MOD_RE.finditer(text):
                mod_name = m.group(1)
                if base_name in {"main.rs", "lib.rs", "mod.rs"}:
                    cand_dir = parent
                else:
                    stem, _ = posixpath.splitext(base_name)
                    cand_dir = posixpath.join(parent, stem) if parent != "." else stem
                for cand in (
                    posixpath.normpath(posixpath.join(cand_dir, f"{mod_name}.rs")),
                    posixpath.normpath(posixpath.join(cand_dir, mod_name, "mod.rs")),
                ):
                    if cand in known_rs and cand != rel:
                        edges.add((rel, cand, "mod"))
                        break

        modules.append(
            ModuleInfo(
                path=rel,
                language="rust",
                package=parent,
                symbols=(),
                is_entrypoint=is_entrypoint,
                is_test=is_test,
            )
        )


def _analyze_go_files(
    root: Path,
    all_files: list[str],
    go_files: list[str],
    packages: set[str],
    modules: list[ModuleInfo],
    edges: set[tuple[str, str, str]],
) -> None:
    go_mod_files = [f for f in all_files if posixpath.basename(f) == "go.mod"]
    if not go_files and not go_mod_files:
        return

    go_module_prefixes: list[tuple[str, str]] = []
    for gm in go_mod_files:
        text = _safe_read_text(root / gm)
        if text:
            m = _GO_MODULE_RE.search(text)
            if m:
                mod_path = m.group(1).strip()
                go_module_prefixes.append((mod_path, _dir_of(gm)))
                packages.add(mod_path)

    pkg_dirs: dict[str, list[str]] = defaultdict(list)
    for rel in go_files:
        pkg_dirs[_dir_of(rel)].append(rel)

    for rel in go_files:
        parent = _dir_of(rel)
        is_test = rel.endswith("_test.go")
        text = _safe_read_text(root / rel)
        pkg_decl = parent
        is_entrypoint = False

        if text is not None:
            pm = _GO_PACKAGE_RE.search(text)
            if pm:
                pkg_decl = pm.group(1)
            if pkg_decl == "main" and _GO_FUNC_MAIN_RE.search(text):
                is_entrypoint = True

            if go_module_prefixes:
                imports: list[str] = [m.group(1) for m in _GO_IMPORT_SINGLE_RE.finditer(text)]
                for block in _GO_IMPORT_BLOCK_RE.finditer(text):
                    imports.extend(m.group(1) for m in _GO_IMPORT_LINE_RE.finditer(block.group(1)))
                for imp in imports:
                    for prefix, mod_root in go_module_prefixes:
                        if imp == prefix or imp.startswith(prefix + "/"):
                            sub = imp[len(prefix) :].lstrip("/")
                            target_dir = posixpath.normpath(posixpath.join(mod_root, sub)) if sub else mod_root
                            for tgt in pkg_dirs.get(target_dir, ()):
                                if tgt != rel and not tgt.endswith("_test.go"):
                                    edges.add((rel, tgt, "import"))
                                    break

        packages.add(parent if parent != "." else pkg_decl)
        modules.append(
            ModuleInfo(
                path=rel,
                language="go",
                package=parent if parent != "." else pkg_decl,
                symbols=(),
                is_entrypoint=is_entrypoint,
                is_test=is_test,
            )
        )


def _resolve_blood_specifier(
    source_rel: str,
    spec: str,
    blood_index: dict[str, str],
    known_blood: set[str],
) -> str | None:
    cleaned = spec.strip().rstrip(";")
    if not cleaned:
        return None
    if cleaned.startswith("."):
        source_dir = _dir_of(source_rel)
        joined = posixpath.normpath(posixpath.join(source_dir, cleaned))
        for cand in (joined, f"{joined}.blood", posixpath.join(joined, "mod.blood")):
            if cand in known_blood:
                return cand
        return None
    if cleaned in known_blood:
        return cleaned
    if f"{cleaned}.blood" in known_blood:
        return f"{cleaned}.blood"
    norm_key = cleaned.replace("::", ".").replace("/", ".")
    if norm_key in blood_index:
        return blood_index[norm_key]
    parts = norm_key.split(".")
    for i in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in blood_index:
            return blood_index[prefix]
    return None


def _analyze_blood_files(
    root: Path,
    all_files: list[str],
    blood_files: list[str],
    packages: set[str],
    modules: list[ModuleInfo],
    edges: set[tuple[str, str, str]],
) -> None:
    manifest_names = {"package.blood", "workspace.blood"}
    manifest_files = [f for f in all_files if posixpath.basename(f) in manifest_names]
    if not blood_files and not manifest_files:
        return

    for rel in manifest_files:
        text = _safe_read_text(root / rel)
        pkg_name = ""
        if text:
            m = _BLOOD_MANIFEST_NAME_RE.search(text)
            if m:
                pkg_name = (m.group(1) or m.group(2) or "").strip()
        if pkg_name:
            packages.add(pkg_name)
        else:
            d = _dir_of(rel)
            packages.add(d if d != "." else "(root)")

    known_blood = set(blood_files)
    blood_index: dict[str, str] = {}
    for rel in blood_files:
        if posixpath.basename(rel) in manifest_names:
            continue
        stem = rel.removesuffix(".blood")
        mod_key = stem.replace("/", ".")
        blood_index[mod_key] = rel
        if mod_key.startswith("src.") and len(mod_key) > 4:
            blood_index.setdefault(mod_key[4:], rel)
        base_stem = posixpath.basename(stem)
        blood_index.setdefault(base_stem, rel)

    for rel in blood_files:
        base_name = posixpath.basename(rel)
        pkg = _dir_of(rel)
        if base_name in manifest_names:
            packages.add(pkg if pkg != "." else "(root)")
        is_test = base_name.startswith("test_") or base_name.endswith("_test.blood") or _is_under_dir(rel, "tests")
        is_entrypoint = base_name == "main.blood"

        if base_name not in manifest_names:
            text = _safe_read_text(root / rel)
            if text is not None:
                for match in _BLOOD_IMPORT_RE.finditer(text):
                    kind = match.group(1)
                    spec = match.group(2)
                    target = _resolve_blood_specifier(rel, spec, blood_index, known_blood)
                    if target and target != rel:
                        edges.add((rel, target, kind))

        modules.append(
            ModuleInfo(
                path=rel,
                language="blood",
                package=pkg,
                symbols=(),
                is_entrypoint=is_entrypoint,
                is_test=is_test,
            )
        )


def discover_build_and_test_commands(
    root: Path,
    all_files: list[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Statically discover build and test commands across Python, Rust, Node/TS, and Blood."""
    build_cmds: list[str] = []
    test_cmds: list[str] = []
    file_set = set(all_files)
    basenames = {posixpath.basename(f) for f in all_files}

    # Python
    has_pyproject = "pyproject.toml" in file_set
    has_setup_py = "setup.py" in file_set
    has_py_tests = any(
        f.endswith(".py")
        and (
            posixpath.basename(f).startswith("test_")
            or posixpath.basename(f).endswith("_test.py")
            or _is_under_dir(f, "tests")
        )
        for f in all_files
    )
    if has_pyproject:
        pyproject_text = _safe_read_text(root / "pyproject.toml") or ""
        if "[build-system]" in pyproject_text:
            build_cmds.append("python -m build")
        if "pytest" in pyproject_text.lower() or has_py_tests or "pytest.ini" in file_set or "conftest.py" in basenames:
            test_cmds.append("pytest")
    elif has_setup_py:
        build_cmds.append("python -m build")
        if has_py_tests:
            test_cmds.append("pytest")
    elif has_py_tests:
        test_cmds.append("pytest")

    # Rust
    if "Cargo.toml" in basenames:
        build_cmds.append("cargo build")
        test_cmds.append("cargo test")

    # TypeScript / Node
    pkg_json_files = [f for f in all_files if posixpath.basename(f) == "package.json"]
    if pkg_json_files:
        if "pnpm-lock.yaml" in file_set:
            pm_run = "pnpm run"
            pm_test = "pnpm test"
        elif "yarn.lock" in file_set:
            pm_run = "yarn"
            pm_test = "yarn test"
        elif "bun.lockb" in file_set or "bun.lock" in file_set:
            pm_run = "bun run"
            pm_test = "bun test"
        else:
            pm_run = "npm run"
            pm_test = "npm test"

        has_node_build = False
        has_node_test = False
        ordered_pjs = sorted(pkg_json_files, key=lambda p: (p != "package.json", p))
        for pj in ordered_pjs:
            text = _safe_read_text(root / pj)
            if not text:
                continue
            try:
                data = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            scripts = data.get("scripts")
            if not isinstance(scripts, dict):
                continue
            build_script = scripts.get("build")
            if isinstance(build_script, str) and build_script.strip() and not has_node_build:
                build_cmds.append(f"{pm_run} build")
                has_node_build = True
            test_script = scripts.get("test")
            if (
                isinstance(test_script, str)
                and test_script.strip()
                and "error: no test specified" not in test_script.lower()
                and not has_node_test
            ):
                test_cmds.append(pm_test)
                has_node_test = True

        if "tsconfig.json" in basenames and not has_node_build:
            build_cmds.append("npx tsc --noEmit")
    elif "tsconfig.json" in basenames:
        build_cmds.append("npx tsc --noEmit")

    # Blood
    if "package.blood" in basenames or "workspace.blood" in basenames or any(f.endswith(".blood") for f in all_files):
        build_cmds.append("blood build")
        test_cmds.append("blood test")

    return tuple(dict.fromkeys(build_cmds)), tuple(dict.fromkeys(test_cmds))


def _discover_boundaries(all_files: list[str], modules: tuple[ModuleInfo, ...]) -> tuple[str, ...]:
    """Return sorted top-level package/workspace directories."""
    boundary_dirs: set[str] = set()
    manifest_names = {
        "pyproject.toml",
        "setup.py",
        "Cargo.toml",
        "package.json",
        "go.mod",
        "package.blood",
        "workspace.blood",
    }
    for mod in modules:
        if "/" in mod.path:
            top = mod.path.split("/", 1)[0]
            if top and not top.startswith("."):
                boundary_dirs.add(top)
    for rel in all_files:
        if "/" in rel and posixpath.basename(rel) in manifest_names:
            top = rel.split("/", 1)[0]
            if top and not top.startswith("."):
                boundary_dirs.add(top)
    return tuple(sorted(boundary_dirs))


def _looks_like_repo_relative_path(token: str) -> bool:
    """Return True if *token* looks like a repo-relative file path."""
    cleaned = token.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    if cleaned.startswith(("-", "/", "$", "<", "{", "#", "http://", "https://")):
        return False
    if "://" in cleaned or cleaned.startswith("*"):
        return False
    # Ignore 64-char hex fingerprints
    if len(cleaned) == 64 and all(c in "0123456789abcdef" for c in cleaned):
        return False
    _, ext = posixpath.splitext(cleaned.rstrip("/"))
    if "/" in cleaned:
        return True
    return ext.lower() in _KNOWN_PATH_EXTS


def detect_stale_template_cruft(
    markdown_text: str,
    repo_root: Path | str | None = None,
) -> tuple[str, ...]:
    """Detect stale template markers and nonexistent backticked repo-relative paths."""
    root = Path(repo_root).resolve() if repo_root is not None else None
    found: list[str] = []
    seen: set[str] = set()
    in_fence = False

    for line in markdown_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        line_lower = line.lower()
        for marker in STALE_TEMPLATE_MARKERS:
            if marker.lower() in line_lower:
                item = f"marker:{marker}"
                if item not in seen:
                    seen.add(item)
                    found.append(item)

        if root is not None:
            for match in _BACKTICK_SPAN_RE.finditer(line):
                token = match.group(1).strip()
                if not _looks_like_repo_relative_path(token):
                    continue
                candidate = token.rstrip("/")
                if not (root / candidate).exists():
                    item = f"missing_path:{token}"
                    if item not in seen:
                        seen.add(item)
                        found.append(item)

    return tuple(found)


def strip_stale_template_cruft(
    markdown_text: str,
    repo_root: Path | str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Remove lines containing stale template cruft and return ``(cleaned_md, stripped_items)``."""
    root = Path(repo_root).resolve() if repo_root is not None else None
    kept_lines: list[str] = []
    stripped_items: list[str] = []
    in_fence = False

    for line in markdown_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            kept_lines.append(line)
            continue
        if in_fence:
            kept_lines.append(line)
            continue

        line_lower = line.lower()
        line_is_stale = False
        for marker in STALE_TEMPLATE_MARKERS:
            if marker.lower() in line_lower:
                line_is_stale = True
                break

        if not line_is_stale and root is not None:
            for match in _BACKTICK_SPAN_RE.finditer(line):
                token = match.group(1).strip()
                if not _looks_like_repo_relative_path(token):
                    continue
                candidate = token.rstrip("/")
                if not (root / candidate).exists():
                    line_is_stale = True
                    break

        if line_is_stale:
            stripped_items.append(line.strip())
        else:
            kept_lines.append(line)

    cleaned = "\n".join(kept_lines)
    if markdown_text.endswith("\n") and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned, tuple(stripped_items)


def _compute_fingerprint(
    *,
    repo_name: str,
    languages: tuple[str, ...],
    packages: tuple[str, ...],
    modules: tuple[ModuleInfo, ...],
    edges: tuple[DependencyEdge, ...],
    entrypoints: tuple[str, ...],
    tests: tuple[str, ...],
    ci_workflows: tuple[str, ...],
    build_commands: tuple[str, ...] = (),
    test_commands: tuple[str, ...] = (),
    boundaries: tuple[str, ...] = (),
) -> str:
    canonical = {
        "repo_name": repo_name,
        "languages": list(languages),
        "packages": list(packages),
        "modules": [m.to_dict() for m in modules],
        "edges": [e.to_dict() for e in edges],
        "entrypoints": list(entrypoints),
        "tests": list(tests),
        "ci_workflows": list(ci_workflows),
        "build_commands": list(build_commands),
        "test_commands": list(test_commands),
        "boundaries": list(boundaries),
    }
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def scan_repo_architecture(repo_root: Path | str) -> ArchitectureMap:
    """Scan a repository and return a deterministic :class:`ArchitectureMap`."""
    root = Path(repo_root).resolve()
    repo_name = root.name or "repository"
    all_files = _walk_repo_files(root)

    py_files: list[str] = []
    js_ts_files: list[str] = []
    rs_files: list[str] = []
    go_files: list[str] = []
    blood_files: list[str] = []
    ci_workflows: list[str] = []

    for rel in all_files:
        _, ext = posixpath.splitext(rel)
        if ext == ".py":
            py_files.append(rel)
        elif ext in _JS_TS_EXT_SET:
            js_ts_files.append(rel)
        elif ext == ".rs":
            rs_files.append(rel)
        elif ext == ".go":
            go_files.append(rel)
        elif ext == ".blood":
            blood_files.append(rel)
        if rel.startswith(".github/workflows/") and ext in {".yml", ".yaml"}:
            ci_workflows.append(rel)

    packages: set[str] = set()
    modules_list: list[ModuleInfo] = []
    edges_set: set[tuple[str, str, str]] = set()

    _analyze_python_files(root, py_files, packages, modules_list, edges_set)
    _analyze_js_ts_files(root, all_files, js_ts_files, packages, modules_list, edges_set)
    _analyze_rust_files(root, all_files, rs_files, packages, modules_list, edges_set)
    _analyze_go_files(root, all_files, go_files, packages, modules_list, edges_set)
    _analyze_blood_files(root, all_files, blood_files, packages, modules_list, edges_set)

    modules_sorted = tuple(sorted(modules_list, key=lambda m: m.path))
    edges_sorted = tuple(
        DependencyEdge(source=s, target=t, kind=k)
        for s, t, k in sorted(edges_set)
    )
    languages_sorted = tuple(sorted({m.language for m in modules_sorted}))
    packages_sorted = tuple(sorted(packages))
    entrypoints_sorted = tuple(sorted({m.path for m in modules_sorted if m.is_entrypoint}))
    tests_sorted = tuple(sorted({m.path for m in modules_sorted if m.is_test}))
    ci_sorted = tuple(sorted(ci_workflows))
    build_commands, test_commands = discover_build_and_test_commands(root, all_files)
    boundaries = _discover_boundaries(all_files, modules_sorted)

    fingerprint = _compute_fingerprint(
        repo_name=repo_name,
        languages=languages_sorted,
        packages=packages_sorted,
        modules=modules_sorted,
        edges=edges_sorted,
        entrypoints=entrypoints_sorted,
        tests=tests_sorted,
        ci_workflows=ci_sorted,
        build_commands=build_commands,
        test_commands=test_commands,
        boundaries=boundaries,
    )

    return ArchitectureMap(
        repo_name=repo_name,
        languages=languages_sorted,
        packages=packages_sorted,
        modules=modules_sorted,
        edges=edges_sorted,
        entrypoints=entrypoints_sorted,
        tests=tests_sorted,
        ci_workflows=ci_sorted,
        fingerprint=fingerprint,
        build_commands=build_commands,
        test_commands=test_commands,
        boundaries=boundaries,
    )


def _sanitize_node_id(raw: str, used: dict[str, str]) -> str:
    base = _NODE_ID_SANITIZE_RE.sub("_", raw).strip("_")
    if not base or base[0].isdigit():
        base = "n_" + base
    node_id = base
    suffix = 2
    while node_id in used and used[node_id] != raw:
        node_id = f"{base}_{suffix}"
        suffix += 1
    used[node_id] = raw
    return node_id


def _escape_mermaid_label(text: str) -> str:
    return text.replace('"', "#quot;").replace("\n", " ").replace("\r", "")


def _render_mermaid_diagram(arch_map: ArchitectureMap) -> list[str]:
    non_test_modules = [m for m in arch_map.modules if not m.is_test]
    used_ids: dict[str, str] = {}
    lines = ["```mermaid", "flowchart TD"]

    if not non_test_modules and not arch_map.packages:
        lines.append('    empty["No source modules discovered"]')
        lines.append("```")
        return lines

    if len(non_test_modules) <= _MAX_MERMAID_MODULE_NODES:
        mod_to_id: dict[str, str] = {}
        for mod in non_test_modules:
            nid = _sanitize_node_id(mod.path, used_ids)
            mod_to_id[mod.path] = nid
            label = _escape_mermaid_label(mod.path)
            lines.append(f'    {nid}["{label}"]')
        edge_count = 0
        for edge in arch_map.edges:
            src_id = mod_to_id.get(edge.source)
            tgt_id = mod_to_id.get(edge.target)
            if src_id and tgt_id and src_id != tgt_id:
                lines.append(f"    {src_id} --> {tgt_id}")
                edge_count += 1
                if edge_count >= _MAX_MERMAID_EDGES:
                    break
    else:
        # Collapse large repos to package-level topology so the diagram stays readable.
        mod_to_pkg: dict[str, str] = {m.path: m.package for m in non_test_modules}
        pkg_names = sorted(set(mod_to_pkg.values()))[:_MAX_MERMAID_MODULE_NODES]
        pkg_set = set(pkg_names)
        pkg_to_id: dict[str, str] = {}
        for pkg in pkg_names:
            nid = _sanitize_node_id(f"pkg_{pkg}", used_ids)
            pkg_to_id[pkg] = nid
            label = _escape_mermaid_label(pkg)
            lines.append(f'    {nid}["{label}"]')
        pkg_edges: set[tuple[str, str]] = set()
        for edge in arch_map.edges:
            sp = mod_to_pkg.get(edge.source)
            tp = mod_to_pkg.get(edge.target)
            if sp and tp and sp != tp and sp in pkg_set and tp in pkg_set:
                pkg_edges.add((sp, tp))
        for sp, tp in sorted(pkg_edges)[:_MAX_MERMAID_EDGES]:
            lines.append(f"    {pkg_to_id[sp]} --> {pkg_to_id[tp]}")

    lines.append("```")
    return lines


def render_living_architecture_md(arch_map: ArchitectureMap) -> str:
    """Render deterministic Markdown for ``.ops/LIVING_ARCHITECTURE.md``."""
    langs_str = ", ".join(arch_map.languages) if arch_map.languages else "none detected"
    lines: list[str] = [
        f"<!-- arch-fingerprint: {arch_map.fingerprint} -->",
        f"# Living Architecture Map — {arch_map.repo_name}",
        "",
        f"- **Detected languages:** {langs_str}",
        f"- **Packages:** {len(arch_map.packages)}",
        f"- **Modules:** {len(arch_map.modules)}",
        f"- **Dependency edges:** {len(arch_map.edges)}",
        f"- **Entrypoints:** {len(arch_map.entrypoints)}",
        f"- **Test files:** {len(arch_map.tests)}",
        f"- **CI workflows:** {len(arch_map.ci_workflows)}",
        f"- **Structural fingerprint:** `{arch_map.fingerprint}`",
        "",
        "## Architecture Diagram",
        "",
    ]
    lines.extend(_render_mermaid_diagram(arch_map))
    lines.extend(["", "## Packages & Modules", ""])

    non_test = [m for m in arch_map.modules if not m.is_test]
    if non_test:
        lines.append("| Path | Language | Package | Symbols |")
        lines.append("| --- | --- | --- | --- |")
        for mod in non_test[:_MAX_TABLE_ROWS]:
            syms = ", ".join(mod.symbols[:8]) if mod.symbols else "-"
            if len(mod.symbols) > 8:
                syms = f"{syms}, ..."
            lines.append(f"| `{mod.path}` | {mod.language} | `{mod.package}` | {syms} |")
        if len(non_test) > _MAX_TABLE_ROWS:
            lines.append(f"\n_... and {len(non_test) - _MAX_TABLE_ROWS} more modules._")
    else:
        lines.append("_No non-test source modules detected._")

    lines.extend(["", "## Entrypoints", ""])
    if arch_map.entrypoints:
        for ep in arch_map.entrypoints:
            lines.append(f"- `{ep}`")
    else:
        lines.append("_No entrypoints detected._")

    lines.extend(["", "## Test Suites", ""])
    if arch_map.tests:
        for test_path in arch_map.tests[:_MAX_TABLE_ROWS]:
            lines.append(f"- `{test_path}`")
        if len(arch_map.tests) > _MAX_TABLE_ROWS:
            lines.append(f"\n_... and {len(arch_map.tests) - _MAX_TABLE_ROWS} more test files._")
    else:
        lines.append("_No test files detected._")

    lines.extend(["", "## CI Workflows", ""])
    if arch_map.ci_workflows:
        for wf in arch_map.ci_workflows:
            lines.append(f"- `{wf}`")
    else:
        lines.append("_No GitHub Actions workflows detected._")

    lines.extend(["", "## Build & Test Commands", ""])
    if arch_map.build_commands or arch_map.test_commands:
        for cmd in arch_map.build_commands:
            lines.append(f"- **Build:** `{cmd}`")
        for cmd in arch_map.test_commands:
            lines.append(f"- **Test:** `{cmd}`")
    else:
        lines.append("_No build or test commands detected._")

    lines.extend(["", "## Boundaries", ""])
    if arch_map.boundaries:
        for boundary in arch_map.boundaries:
            lines.append(f"- `{boundary}/`")
    else:
        lines.append("_No top-level package or workspace boundaries detected._")

    lines.append("")
    return "\n".join(lines)


def _resolve_output_path(repo_root: Path, output_path: Path | str | None) -> Path:
    if output_path is None:
        return repo_root / DEFAULT_ARCH_MAP_REL
    candidate = Path(output_path)
    return candidate if candidate.is_absolute() else (repo_root / candidate)


def _extract_fingerprint(markdown_text: str) -> str | None:
    match = _FINGERPRINT_RE.search(markdown_text)
    return match.group(1) if match else None


def write_living_architecture_map(
    repo_root: Path | str,
    *,
    output_path: Path | str | None = None,
) -> ArchitectureWriteResult:
    """Scan *repo_root* and write the rendered living architecture map."""
    root = Path(repo_root).resolve()
    target = _resolve_output_path(root, output_path)
    arch_map = scan_repo_architecture(root)
    rendered = render_living_architecture_md(arch_map)

    existing = _safe_read_text(target) if target.exists() else None
    changed = existing != rendered
    if changed:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)

    return ArchitectureWriteResult(
        output_path=str(target),
        fingerprint=arch_map.fingerprint,
        changed=changed,
        module_count=len(arch_map.modules),
        edge_count=len(arch_map.edges),
    )


def check_living_architecture_map(
    repo_root: Path | str,
    *,
    output_path: Path | str | None = None,
) -> ArchitectureCheckResult:
    """Verify whether the existing living architecture map matches current topology."""
    root = Path(repo_root).resolve()
    target = _resolve_output_path(root, output_path)
    arch_map = scan_repo_architecture(root)

    if not target.exists():
        return ArchitectureCheckResult(
            up_to_date=False,
            missing=True,
            expected_fingerprint=arch_map.fingerprint,
            actual_fingerprint=None,
            changed_summary="Living architecture map is missing.",
            output_path=str(target),
        )

    existing = _safe_read_text(target) or ""
    actual = _extract_fingerprint(existing)
    if actual is None:
        return ArchitectureCheckResult(
            up_to_date=False,
            missing=False,
            expected_fingerprint=arch_map.fingerprint,
            actual_fingerprint=None,
            changed_summary="Living architecture map is missing a valid arch-fingerprint marker.",
            output_path=str(target),
        )

    if actual == arch_map.fingerprint:
        return ArchitectureCheckResult(
            up_to_date=True,
            missing=False,
            expected_fingerprint=arch_map.fingerprint,
            actual_fingerprint=actual,
            changed_summary="Living architecture map is up to date.",
            output_path=str(target),
        )

    return ArchitectureCheckResult(
        up_to_date=False,
        missing=False,
        expected_fingerprint=arch_map.fingerprint,
        actual_fingerprint=actual,
        changed_summary=(
            f"Fingerprint mismatch: expected {arch_map.fingerprint[:12]}, "
            f"found {actual[:12]}."
        ),
        output_path=str(target),
    )


__all__ = [
    "DEFAULT_ARCH_MAP_REL",
    "STALE_TEMPLATE_MARKERS",
    "ArchitectureCheckResult",
    "ArchitectureMap",
    "ArchitectureWriteResult",
    "DependencyEdge",
    "ModuleInfo",
    "check_living_architecture_map",
    "detect_stale_template_cruft",
    "discover_build_and_test_commands",
    "render_living_architecture_md",
    "scan_repo_architecture",
    "strip_stale_template_cruft",
    "write_living_architecture_map",
]
