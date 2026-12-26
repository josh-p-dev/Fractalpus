"""Fail-closed Phase-4 Semantic Verification Gate & Semistructured AST Merge Driver.

Pure Python 3.10+ stdlib-first (``python -I`` compatible, zero ``sys.path``
mutations). Implements:

- Semistructured AST merge driver (``auto | mergiraf | weave | off``) with
  built-in pure-Python polyglot 3-way declaration merging (Python, TS/JS,
  Rust, Go) and external ``mergiraf`` / ``weave`` driver support.
- 3-stage fail-closed Phase-4 Semantic Verification Gate:
  1. Zero-ERROR AST parse, conflict-marker check, duplicate-definition check,
     cross-file & same-file call-site signature contract verification, and
     silent semantic clobbering detection.
  2. ``Cone_1(delta)`` reverse-dependency discovery, cross-file internal import
     resolution, and scoped lint/type checks.
  3. ``incremental_ci.py`` affected cone tests + ``ALWAYS_ON_INVARIANT_TESTS``.
"""

from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

AST_MERGE_DRIVERS: tuple[str, ...] = ("auto", "mergiraf", "weave", "off")

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    "target",
    "dist",
    "build",
    ".ops",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
})

_PY_EXTS: frozenset[str] = frozenset({".py"})
_TS_EXTS: frozenset[str] = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
_RS_EXTS: frozenset[str] = frozenset({".rs"})
_GO_EXTS: frozenset[str] = frozenset({".go"})
_ALL_EXTS: frozenset[str] = _PY_EXTS | _TS_EXTS | _RS_EXTS | _GO_EXTS

_TS_EXT_ORDER: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}(?:\s|$)|={7}$|>{7}(?:\s|$))")

# TypeScript / JS regexes
_TS_IMPORT_FROM_RE = re.compile(
    r"""^\s*import\s+(?:type\s+)?(.+?)\s+from\s+['"]([^'"]+)['"]\s*;?""",
    re.MULTILINE,
)
_TS_REEXPORT_FROM_RE = re.compile(
    r"""^\s*export\s+(\*|\{[^}]+\})\s+from\s+['"]([^'"]+)['"]\s*;?""",
    re.MULTILINE,
)
_TS_FUNC_DECL_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)"
)
_TS_ARROW_DECL_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"(?:\s*:\s*[^=]+)?\s*=\s*(?:async\s+)?(?:<[^>]*>)?\s*\(([^)]*)\)\s*(?::\s*[^=]+)?\s*=>"
)
_TS_CLASS_DECL_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_TS_VAR_DECL_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_TS_TYPE_DECL_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_TS_EXPORT_NAMED_RE = re.compile(r"^export\s+\{([^}]+)\}")

# Rust regexes
_RS_FN_DECL_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+|extern\s+(?:\"[^\"]*\"\s+)?)*"
    r"fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)"
)
_RS_ITEM_DECL_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?(struct|enum|trait|type|const|static|mod)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_RS_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);")
_RS_USE_START_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+")
_RS_MOD_DECL_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")

# Go regexes
_GO_PKG_RE = re.compile(r"^package\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GO_FUNC_DECL_RE = re.compile(
    r"^func\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\(([^)]*)\)"
)
_GO_METHOD_DECL_RE = re.compile(
    r"^func\s+\(([^)]*)\)\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)"
)
_GO_TYPE_DECL_RE = re.compile(r"^type\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GO_VAR_CONST_RE = re.compile(r"^(?:const|var)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GO_IMPORT_SINGLE_RE = re.compile(r'^import\s+(?:[A-Za-z_.][A-Za-z0-9_]*\s+)?"([^"]+)"')
_GO_IMPORT_ITEM_RE = re.compile(r'^\s*(?:[A-Za-z_.][A-Za-z0-9_]*\s+)?"([^"]+)"')
_GO_MOD_MODULE_RE = re.compile(r"^\s*module\s+(\S+)", re.MULTILINE)

_PY_OVERLOAD_DECORATORS: frozenset[str] = frozenset({"overload", "typing.overload"})
_PY_BUILTINS: frozenset[str] = frozenset(dir(builtins))


def normalize_ast_merge_driver(driver: str) -> str:
    """Validate and normalize an AST merge driver name."""
    if not isinstance(driver, str):
        raise ValueError(
            f"Unknown ast_merge_driver {driver!r}; expected one of {AST_MERGE_DRIVERS}"
        )
    norm = driver.strip().lower()
    if norm not in AST_MERGE_DRIVERS:
        raise ValueError(
            f"Unknown ast_merge_driver {driver!r}; expected one of {AST_MERGE_DRIVERS}"
        )
    return norm


def _norm_rel(path: str) -> str:
    s = path.strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _detect_lang(rel_path: str) -> str | None:
    ext = os.path.splitext(rel_path)[1].lower()
    if ext in _PY_EXTS:
        return "python"
    if ext in _TS_EXTS:
        return "typescript"
    if ext in _RS_EXTS:
        return "rust"
    if ext in _GO_EXTS:
        return "go"
    return None


@dataclass(frozen=True)
class SemanticViolation:
    """Single fail-closed semantic violation discovered by Phase-4 gate."""

    stage: str
    severity: str
    file_path: str
    symbol: str | None
    message: str
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "severity": self.severity,
            "file_path": self.file_path,
            "symbol": self.symbol,
            "message": self.message,
            "line": self.line,
        }


@dataclass(frozen=True)
class Phase4GateResult:
    """Result of the 3-stage fail-closed Phase-4 Semantic Verification Gate."""

    passed: bool
    verdict: str
    changed_files: tuple[str, ...]
    cone_files: tuple[str, ...]
    stages: dict[str, dict[str, Any]]
    violations: tuple[SemanticViolation, ...]
    selected_tests: tuple[str, ...]
    repair_packet: dict[str, Any] | None
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "verdict": self.verdict,
            "changed_files": list(self.changed_files),
            "cone_files": list(self.cone_files),
            "stages": self.stages,
            "violations": [v.to_dict() for v in self.violations],
            "selected_tests": list(self.selected_tests),
            "repair_packet": self.repair_packet,
            "duration_ms": round(self.duration_ms, 2),
        }


@dataclass(frozen=True)
class SemistructuredMergeResult:
    """Result of running a semistructured AST merge followed by Phase-4 gate."""

    ok: bool
    driver_requested: str
    driver_used: str
    merged_files: tuple[str, ...]
    conflict_files: tuple[str, ...]
    phase4_result: Phase4GateResult | None
    verdict: str
    repair_packet: dict[str, Any] | None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "driver_requested": self.driver_requested,
            "driver_used": self.driver_used,
            "merged_files": list(self.merged_files),
            "conflict_files": list(self.conflict_files),
            "phase4_result": self.phase4_result.to_dict() if self.phase4_result else None,
            "verdict": self.verdict,
            "repair_packet": self.repair_packet,
            "error": self.error,
        }


def _build_repair_packet(
    *,
    verdict: str,
    changed_files: Sequence[str],
    cone_files: Sequence[str],
    stages: Mapping[str, dict[str, Any]],
    violations: Sequence[SemanticViolation],
    selected_tests: Sequence[str],
    error: str | None = None,
) -> dict[str, Any]:
    failed_stages = [name for name, info in stages.items() if not info.get("ok", False)]
    packet: dict[str, Any] = {
        "verdict": verdict,
        "changed_files": list(changed_files),
        "cone_files": list(cone_files),
        "failed_stages": failed_stages,
        "violation_count": len(violations),
        "violations": [v.to_dict() for v in violations],
        "selected_tests": list(selected_tests),
    }
    if error:
        packet["error"] = error
    return packet


# ---------------------------------------------------------------------------
# Subprocess helper
# ---------------------------------------------------------------------------


def _run_cmd(
    cmd: list[str],
    cwd: Path,
    *,
    timeout_s: float = 60.0,
    command_runner: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    if command_runner is not None:
        res = command_runner(cmd, str(cwd))
        if hasattr(res, "returncode"):
            return int(res.returncode), str(getattr(res, "stdout", "") or ""), str(getattr(res, "stderr", "") or "")
        if isinstance(res, tuple) and len(res) == 3:
            return int(res[0]), str(res[1] or ""), str(res[2] or "")
        raise TypeError(f"Unsupported command_runner return value: {type(res).__name__}")
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_s,
            env=dict(env) if env is not None else None,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout_s}s: {' '.join(cmd)}"
    except OSError as exc:
        return 127, "", f"Failed to execute {cmd[0]}: {exc}"


# ---------------------------------------------------------------------------
# Repo discovery & Cone_1(delta)
# ---------------------------------------------------------------------------


def _walk_repo_source_files(repo_root: Path) -> list[str]:
    files: list[str] = []
    if not repo_root.is_dir():
        return files
    root_str = str(repo_root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in _ALL_EXTS:
                continue
            abs_p = Path(dirpath) / fname
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            files.append(rel)
    return files


def _build_py_module_index(file_set: set[str]) -> dict[str, str]:
    index: dict[str, str] = {}
    for rel in file_set:
        if not rel.endswith(".py"):
            continue
        if rel.endswith("/__init__.py"):
            mod = rel[: -len("/__init__.py")].replace("/", ".")
            if mod:
                index[mod] = rel
        elif rel == "__init__.py":
            continue
        else:
            mod = rel[:-3].replace("/", ".")
            index[mod] = rel
    return index


def _resolve_py_import(
    importing_file: str,
    module: str | None,
    level: int,
    py_index: dict[str, str],
) -> str | None:
    if level > 0:
        parts = importing_file.split("/")
        pkg_parts = parts[:-1]
        up = level - 1
        if up > len(pkg_parts):
            return None
        base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
        full_mod = ".".join(base_parts + module.split(".")) if module else ".".join(base_parts)
        return py_index.get(full_mod)
    if not module:
        return None
    return py_index.get(module)


def _resolve_ts_specifier(importing_file: str, specifier: str, file_set: set[str]) -> str | None:
    if not specifier.startswith("."):
        return None
    base_dir = posixpath.dirname(importing_file)
    joined = posixpath.normpath(posixpath.join(base_dir, specifier))
    if joined in file_set:
        return joined
    # Handle .js -> .ts ESM mapping
    stem, ext = posixpath.splitext(joined)
    if ext in (".js", ".mjs", ".cjs"):
        for cand_ext in _TS_EXT_ORDER:
            cand = stem + cand_ext
            if cand in file_set:
                return cand
    for cand_ext in _TS_EXT_ORDER:
        cand = joined + cand_ext
        if cand in file_set:
            return cand
    for cand_ext in _TS_EXT_ORDER:
        cand = posixpath.join(joined, "index" + cand_ext)
        if cand in file_set:
            return cand
    return None


def _resolve_rs_mod_path(importing_file: str, mod_segments: Sequence[str], file_set: set[str]) -> str | None:
    if not mod_segments:
        return None
    parts = list(mod_segments)
    base_prefix = "src" if any(f.startswith("src/") for f in file_set if f.endswith(".rs")) else ""
    candidates: list[str] = []
    if base_prefix:
        rel_join = "/".join([base_prefix, *parts])
        candidates.extend([f"{rel_join}.rs", f"{rel_join}/mod.rs"])
    rel_join_root = "/".join(parts)
    candidates.extend([f"{rel_join_root}.rs", f"{rel_join_root}/mod.rs"])
    # Relative to importing file's directory
    imp_dir = posixpath.dirname(importing_file)
    if imp_dir:
        rel_dir = posixpath.join(imp_dir, *parts)
        candidates.extend([f"{rel_dir}.rs", f"{rel_dir}/mod.rs"])
    for cand in candidates:
        norm = posixpath.normpath(cand)
        if norm in file_set:
            return norm
    return None


def _read_go_module_prefix(repo_root: Path) -> str | None:
    go_mod = repo_root / "go.mod"
    if not go_mod.is_file():
        return None
    try:
        text = go_mod.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _GO_MOD_MODULE_RE.search(text)
    return m.group(1).strip().strip('"') if m else None


def _extract_go_imports_from_source(source: str) -> list[tuple[str, str]]:
    """Return list of ``(alias, import_path)`` tuples from Go source."""
    results: list[tuple[str, str]] = []
    lines = source.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("//"):
            i += 1
            continue
        m_single = re.match(r'^import\s+(?:([A-Za-z_.][A-Za-z0-9_]*)\s+)?"([^"]+)"', stripped)
        if m_single:
            results.append((m_single.group(1) or "", m_single.group(2)))
            i += 1
            continue
        if re.match(r"^import\s*\(", stripped):
            i += 1
            while i < len(lines):
                inner = lines[i].strip()
                if inner.startswith(")"):
                    break
                if not inner or inner.startswith("//"):
                    i += 1
                    continue
                m_item = re.match(r'^(?:([A-Za-z_.][A-Za-z0-9_]*)\s+)?"([^"]+)"', inner)
                if m_item:
                    results.append((m_item.group(1) or "", m_item.group(2)))
                i += 1
        i += 1
    return results


def _resolve_go_import_dir(import_path: str, go_mod_prefix: str | None) -> str | None:
    if not go_mod_prefix:
        return None
    prefix = go_mod_prefix.rstrip("/")
    if import_path == prefix:
        return ""
    if import_path.startswith(prefix + "/"):
        return import_path[len(prefix) + 1 :].strip("/")
    return None


def _extract_rs_use_targets(
    rel_path: str, expr: str, file_set: set[str]
) -> tuple[set[str], list[tuple[str, str, str]]]:
    """Parse a Rust ``use`` expression into target files and ``(mod_alias_or_file, sym, local)`` tuples."""
    deps: set[str] = set()
    items: list[tuple[str, str, str]] = []  # (target_file, orig_sym, local_name)
    cleaned = re.sub(r"\s+", " ", expr.strip())
    if not cleaned.startswith("crate::"):
        return deps, items
    rest = cleaned[len("crate::") :].strip()
    if "{" in rest and rest.endswith("}"):
        prefix_part, brace_part = rest.split("{", 1)
        prefix_segs = [s.strip() for s in prefix_part.rstrip(":").split("::") if s.strip()]
        inner = brace_part[:-1]
        tgt = _resolve_rs_mod_path(rel_path, prefix_segs, file_set) if prefix_segs else None
        if tgt:
            deps.add(tgt)
        for part in _split_top_level_commas(inner):
            p = part.strip()
            if not p or p == "*" or "{" in p:
                continue
            if " as " in p:
                orig, alias = [x.strip() for x in p.split(" as ", 1)]
            else:
                orig = alias = p
            if orig == "self" and prefix_segs:
                if tgt:
                    items.append((tgt, "", alias if alias != "self" else prefix_segs[-1]))
            elif tgt and "::" not in orig:
                items.append((tgt, orig, alias))
            elif "::" in orig:
                sub_segs = prefix_segs + [s.strip() for s in orig.split("::") if s.strip()]
                if len(sub_segs) >= 2:
                    sub_tgt = _resolve_rs_mod_path(rel_path, sub_segs[:-1], file_set)
                    if sub_tgt:
                        deps.add(sub_tgt)
                        items.append((sub_tgt, sub_segs[-1], alias))
    else:
        if " as " in rest:
            path_part, alias = [x.strip() for x in rest.split(" as ", 1)]
        else:
            path_part, alias = rest, ""
        segs = [s.strip() for s in path_part.split("::") if s.strip()]
        if len(segs) >= 1:
            # First check if the full path is itself a module (e.g. `use crate::math;`)
            mod_tgt = _resolve_rs_mod_path(rel_path, segs, file_set)
            if mod_tgt:
                deps.add(mod_tgt)
                items.append((mod_tgt, "", alias or segs[-1]))
            elif len(segs) >= 2:
                tgt = _resolve_rs_mod_path(rel_path, segs[:-1], file_set)
                if tgt:
                    deps.add(tgt)
                    sym = segs[-1]
                    if sym != "*":
                        items.append((tgt, sym, alias or sym))
    return deps, items


def _extract_file_imports(
    rel_path: str,
    source: str,
    file_set: set[str],
    py_index: dict[str, str],
    go_mod_prefix: str | None = None,
) -> set[str]:
    lang = _detect_lang(rel_path)
    deps: set[str] = set()
    if lang == "python":
        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError:
            return deps
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    tgt = py_index.get(alias.name)
                    if tgt:
                        deps.add(tgt)
            elif isinstance(node, ast.ImportFrom):
                tgt = _resolve_py_import(rel_path, node.module, node.level, py_index)
                if tgt:
                    deps.add(tgt)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_mod = f"{node.module}.{alias.name}" if node.module else alias.name
                    sub_tgt = _resolve_py_import(rel_path, sub_mod, node.level, py_index)
                    if sub_tgt:
                        deps.add(sub_tgt)
    elif lang == "typescript":
        for m in _TS_IMPORT_FROM_RE.finditer(source):
            tgt = _resolve_ts_specifier(rel_path, m.group(2), file_set)
            if tgt:
                deps.add(tgt)
        for m in _TS_REEXPORT_FROM_RE.finditer(source):
            tgt = _resolve_ts_specifier(rel_path, m.group(2), file_set)
            if tgt:
                deps.add(tgt)
    elif lang == "rust":
        stripped_src = _strip_comments_and_strings(source, lang="rust")
        for m_use in re.finditer(r"(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", stripped_src):
            use_deps, _ = _extract_rs_use_targets(rel_path, m_use.group(1), file_set)
            deps.update(use_deps)
        for line in stripped_src.splitlines():
            m_mod = _RS_MOD_DECL_RE.match(line)
            if m_mod:
                tgt = _resolve_rs_mod_path(rel_path, [m_mod.group(1)], file_set)
                if tgt:
                    deps.add(tgt)
    elif lang == "go":
        # Same-directory Go files share package scope
        my_dir = posixpath.dirname(rel_path)
        for other in file_set:
            if other != rel_path and other.endswith(".go") and posixpath.dirname(other) == my_dir:
                deps.add(other)
        # Cross-package internal Go imports via go.mod module prefix
        if go_mod_prefix:
            for _alias, imp_path in _extract_go_imports_from_source(source):
                imp_dir = _resolve_go_import_dir(imp_path, go_mod_prefix)
                if imp_dir is not None:
                    for other in file_set:
                        if other.endswith(".go") and posixpath.dirname(other) == imp_dir:
                            deps.add(other)
    deps.discard(rel_path)
    return deps


def discover_cone_1(repo_root: Path, changed_files: Sequence[str]) -> tuple[list[str], dict[str, set[str]]]:
    """Compute ``Cone_1(delta)``: changed files plus 1-hop reverse-dependency importers."""
    norm_changed = sorted({_norm_rel(f) for f in changed_files if _norm_rel(f)})
    all_files = _walk_repo_source_files(repo_root)
    file_set = set(all_files) | set(norm_changed)
    py_index = _build_py_module_index(file_set)
    go_mod_prefix = _read_go_module_prefix(repo_root)

    forward: dict[str, set[str]] = {}
    reverse: dict[str, set[str]] = {}

    for rel in all_files:
        full = repo_root / rel
        try:
            src = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        deps = _extract_file_imports(rel, src, file_set, py_index, go_mod_prefix=go_mod_prefix)
        forward[rel] = deps
        for dep in deps:
            reverse.setdefault(dep, set()).add(rel)

    cone: set[str] = set(norm_changed)
    for f in norm_changed:
        cone.update(reverse.get(f, ()))
        # Go same-package peers
        if f.endswith(".go"):
            f_dir = posixpath.dirname(f)
            for other in all_files:
                if other.endswith(".go") and posixpath.dirname(other) == f_dir:
                    cone.add(other)

    return sorted(cone), forward


# ---------------------------------------------------------------------------
# Lexical delimiter & conflict-marker checks (polyglot)
# ---------------------------------------------------------------------------


def _check_conflict_markers(rel_path: str, source: str) -> list[SemanticViolation]:
    violations: list[SemanticViolation] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        if _CONFLICT_MARKER_RE.match(line):
            violations.append(
                SemanticViolation(
                    stage="ast_parse",
                    severity="ERROR",
                    file_path=rel_path,
                    symbol=None,
                    message=f"Leftover git conflict marker at line {lineno}: {line.strip()[:40]}",
                    line=lineno,
                )
            )
            break
    return violations


def _strip_comments_and_strings(source: str, *, lang: str) -> str:
    """Replace comments and string literal contents with spaces while preserving length and newlines."""
    out: list[str] = []
    n = len(source)
    i = 0
    while i < n:
        ch = source[i]
        # Line comment //
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i)
            if nl == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (nl - i))
            i = nl
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                chunk = source[i:]
                out.append("".join("\n" if c == "\n" else " " for c in chunk))
                break
            chunk = source[i : end + 2]
            out.append("".join("\n" if c == "\n" else " " for c in chunk))
            i = end + 2
            continue
        # String literals
        if ch in ('"', "`") or (ch == "'" and lang in ("typescript", "go")):
            quote = ch
            out.append(quote)
            i += 1
            while i < n:
                c = source[i]
                if c == "\n":
                    out.append("\n")
                    i += 1
                    if quote != "`":
                        break
                    continue
                if c == "\\" and quote != "`" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                    continue
                if c == quote:
                    out.append(quote)
                    i += 1
                    break
                out.append(" ")
                i += 1
            continue
        # Rust char literal vs lifetime
        if ch == "'" and lang == "rust":
            if i + 2 < n and source[i + 1] == "\\" and i + 3 < n and source[i + 3] == "'":
                out.append("'  '")
                i += 4
                continue
            if i + 2 < n and source[i + 1] != "\n" and source[i + 2] == "'":
                out.append("' '")
                i += 3
                continue
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_matching_delim(
    stripped_source: str, open_pos: int, open_ch: str, close_ch: str
) -> int:
    """Return index of matching ``close_ch`` for ``open_ch`` at ``open_pos``, or -1."""
    depth = 0
    n = len(stripped_source)
    for i in range(open_pos, n):
        c = stripped_source[i]
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _scan_balanced_delimiters(rel_path: str, source: str, *, lang: str) -> list[SemanticViolation]:
    """Lexical syntax & balanced delimiter check for TS/JS, Rust, and Go."""
    stack: list[tuple[str, int]] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closers = {")": "(", "]": "[", "}": "{"}
    n = len(source)
    i = 0
    line = 1
    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        # Line comment //
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i)
            if nl == -1:
                break
            i = nl
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                return [
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=None,
                        message=f"Unterminated block comment starting at line {line}",
                        line=line,
                    )
                ]
            line += source[i : end + 2].count("\n")
            i = end + 2
            continue
        # String literals
        if ch in ('"', "`") or (ch == "'" and lang in ("typescript", "go")):
            quote = ch
            start_line = line
            i += 1
            closed = False
            while i < n:
                c = source[i]
                if c == "\n":
                    line += 1
                    if quote != "`":
                        break
                if c == "\\" and quote != "`":
                    i += 2
                    continue
                if c == quote:
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return [
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=None,
                        message=f"Unterminated string literal ({quote}) starting at line {start_line}",
                        line=start_line,
                    )
                ]
            continue
        # Rust char literal vs lifetime ('a vs 'a')
        if ch == "'" and lang == "rust":
            # Check char literal like 'x' or '\n'
            if i + 2 < n and source[i + 1] == "\\" and i + 3 < n and source[i + 3] == "'":
                i += 4
                continue
            if i + 2 < n and source[i + 1] != "\n" and source[i + 2] == "'":
                i += 3
                continue
            i += 1
            continue
        if ch in pairs:
            stack.append((ch, line))
        elif ch in closers:
            if not stack or stack[-1][0] != closers[ch]:
                return [
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=None,
                        message=f"Unmatched closing delimiter '{ch}' at line {line}",
                        line=line,
                    )
                ]
            stack.pop()
        i += 1

    if stack:
        open_ch, open_line = stack[-1]
        return [
            SemanticViolation(
                stage="ast_parse",
                severity="ERROR",
                file_path=rel_path,
                symbol=None,
                message=f"Unclosed delimiter '{open_ch}' opened at line {open_line}",
                line=open_line,
            )
        ]
    return []


# ---------------------------------------------------------------------------
# Python AST symbol, signature & call-site verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PyFuncSig:
    name: str
    file_path: str
    line: int
    posonly_names: tuple[str, ...]
    arg_names: tuple[str, ...]
    kwonly_names: tuple[str, ...]
    required_pos_count: int
    max_pos_count: int | None
    valid_kw_names: frozenset[str]
    required_kwonly: frozenset[str]
    has_vararg: bool
    has_kwarg: bool


def _decorator_name(dec: ast.expr) -> str:
    if isinstance(dec, ast.Name):
        return dec.id
    if isinstance(dec, ast.Attribute):
        parent = _decorator_name(dec.value)
        return f"{parent}.{dec.attr}" if parent else dec.attr
    if isinstance(dec, ast.Call):
        return _decorator_name(dec.func)
    return ""


def _is_overload_or_accessor(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        dname = _decorator_name(dec)
        if dname in _PY_OVERLOAD_DECORATORS or dname.endswith(".overload"):
            return True
        if dname.endswith(".setter") or dname.endswith(".deleter") or dname.endswith(".getter"):
            return True
    return False


def _extract_py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef, rel_path: str) -> _PyFuncSig:
    args = node.args
    posonly = tuple(a.arg for a in args.posonlyargs)
    regular = tuple(a.arg for a in args.args)
    kwonly = tuple(a.arg for a in args.kwonlyargs)
    total_pos = len(posonly) + len(regular)
    num_defaults = len(args.defaults)
    required_pos = max(0, total_pos - num_defaults)
    has_vararg = args.vararg is not None
    has_kwarg = args.kwarg is not None
    max_pos = None if has_vararg else total_pos
    req_kwonly = frozenset(
        a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is None
    )
    return _PyFuncSig(
        name=node.name,
        file_path=rel_path,
        line=node.lineno,
        posonly_names=posonly,
        arg_names=regular,
        kwonly_names=kwonly,
        required_pos_count=required_pos,
        max_pos_count=max_pos,
        valid_kw_names=frozenset(regular) | frozenset(kwonly),
        required_kwonly=req_kwonly,
        has_vararg=has_vararg,
        has_kwarg=has_kwarg,
    )


def _extract_py_exported_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    names.add(tgt.id)
                elif isinstance(tgt, (ast.Tuple, ast.List)):
                    for elt in tgt.elts:
                        if isinstance(elt, ast.Name):
                            names.add(elt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
    return names


def _collect_py_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_py_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_py_target_names(target.value, out)


def _collect_py_block_locals(stmts: Sequence[ast.stmt]) -> set[str]:
    """Collect names bound directly in a scope body (not descending into nested defs/classes)."""
    names: set[str] = set()
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
            continue
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
            continue
        if isinstance(node, ast.Assign):
            for t in node.targets:
                _collect_py_target_names(t, names)
        elif isinstance(node, ast.AnnAssign):
            _collect_py_target_names(node.target, names)
        elif isinstance(node, ast.AugAssign):
            _collect_py_target_names(node.target, names)
        elif isinstance(node, ast.NamedExpr):
            names.add(node.target.id)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_py_target_names(node.target, names)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _collect_py_target_names(item.optional_vars, names)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                names.add(node.name)
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                stack.append(child)
    return names


def _check_py_unresolved_calls(
    rel_path: str,
    tree: ast.Module,
    mod_bindings: dict[str, str],
    exports_by_file: dict[str, set[str]],
    parsed_trees: dict[str, ast.Module],
) -> list[SemanticViolation]:
    violations: list[SemanticViolation] = []
    has_star_import = any(
        isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
        for n in ast.walk(tree)
    )

    def _visit_node(node: ast.AST, scopes: list[set[str]], in_class: bool = False) -> None:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and not has_star_import:
                fname = node.func.id
                if fname not in _PY_BUILTINS and not any(fname in sc for sc in scopes):
                    violations.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=rel_path,
                            symbol=fname,
                            message=(
                                f"Unresolved/deleted callee '{fname}' called at line {node.lineno}"
                            ),
                            line=node.lineno,
                        )
                    )
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                mod_file = mod_bindings.get(node.func.value.id)
                if mod_file is not None and mod_file in parsed_trees:
                    if node.func.attr not in exports_by_file.get(mod_file, set()):
                        violations.append(
                            SemanticViolation(
                                stage="deleted_callee",
                                severity="ERROR",
                                file_path=rel_path,
                                symbol=node.func.attr,
                                message=(
                                    f"Unresolved/deleted callee '{node.func.value.id}.{node.func.attr}' "
                                    f"is not defined/exported in '{mod_file}'"
                                ),
                                line=node.lineno,
                            )
                        )
            for child in ast.iter_child_nodes(node):
                _visit_node(child, scopes, in_class=in_class)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit_node(dec, scopes, in_class=in_class)
            for default in node.args.defaults:
                _visit_node(default, scopes, in_class=in_class)
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    _visit_node(kw_default, scopes, in_class=in_class)
            local_scope: set[str] = set()
            for a in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ):
                local_scope.add(a.arg)
            if node.args.vararg:
                local_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                local_scope.add(node.args.kwarg.arg)
            local_scope.update(_collect_py_block_locals(node.body))
            new_scopes = scopes + [local_scope]
            for stmt in node.body:
                _visit_node(stmt, new_scopes, in_class=False)
            return

        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit_node(dec, scopes, in_class=in_class)
            for base in node.bases:
                _visit_node(base, scopes, in_class=in_class)
            for kw in node.keywords:
                _visit_node(kw, scopes, in_class=in_class)
            cls_scope = _collect_py_block_locals(node.body)
            new_scopes = scopes + [cls_scope]
            for stmt in node.body:
                _visit_node(stmt, new_scopes, in_class=True)
            return

        if isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                _visit_node(default, scopes, in_class=in_class)
            lam_scope = {a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
            if node.args.vararg:
                lam_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                lam_scope.add(node.args.kwarg.arg)
            _visit_node(node.body, scopes + [lam_scope], in_class=False)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_scope: set[str] = set()
            for gen in node.generators:
                _visit_node(gen.iter, scopes + [comp_scope], in_class=in_class)
                _collect_py_target_names(gen.target, comp_scope)
                for if_clause in gen.ifs:
                    _visit_node(if_clause, scopes + [comp_scope], in_class=in_class)
            if isinstance(node, ast.DictComp):
                _visit_node(node.key, scopes + [comp_scope], in_class=in_class)
                _visit_node(node.value, scopes + [comp_scope], in_class=in_class)
            else:
                _visit_node(node.elt, scopes + [comp_scope], in_class=in_class)
            return

        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
            if node.value is not None:
                _visit_node(node.value, scopes, in_class=in_class)
            return

        for child in ast.iter_child_nodes(node):
            _visit_node(child, scopes, in_class=in_class)

    module_scope = _collect_py_block_locals(tree.body)
    for stmt in tree.body:
        _visit_node(stmt, [module_scope], in_class=False)
    return violations


def _verify_python_cone(
    repo_root: Path,
    py_cone_files: Sequence[str],
    all_file_set: set[str],
    py_index: dict[str, str],
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    """Return ``(stage1_violations, stage2_import_violations)`` for Python files."""
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    parsed_trees: dict[str, ast.Module] = {}
    sigs_by_file: dict[str, dict[str, _PyFuncSig]] = {}
    exports_by_file: dict[str, set[str]] = {}

    # Parse all Python files in cone + their direct internal targets
    files_to_parse: set[str] = set(py_cone_files)
    queue: list[str] = list(py_cone_files)
    seen: set[str] = set()

    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        full = repo_root / rel
        if not full.is_file():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        if rel in files_to_parse:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            if rel in files_to_parse:
                stage1.append(
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel,
                        symbol=None,
                        message=f"Python SyntaxError: {exc.msg}",
                        line=exc.lineno,
                    )
                )
            continue

        parsed_trees[rel] = tree
        exports_by_file[rel] = _extract_py_exported_names(tree)
        file_sigs: dict[str, _PyFuncSig] = {}
        seen_defs: dict[str, int] = {}

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not _is_overload_or_accessor(node):
                    if node.name in seen_defs and rel in files_to_parse:
                        stage1.append(
                            SemanticViolation(
                                stage="symbol_binding",
                                severity="ERROR",
                                file_path=rel,
                                symbol=node.name,
                                message=(
                                    f"Duplicate top-level definition '{node.name}' "
                                    f"(first defined at line {seen_defs[node.name]})"
                                ),
                                line=node.lineno,
                            )
                        )
                    seen_defs[node.name] = node.lineno
                    file_sigs[node.name] = _extract_py_func_sig(node, rel)
            elif isinstance(node, ast.ClassDef):
                if node.name in seen_defs and rel in files_to_parse:
                    stage1.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel,
                            symbol=node.name,
                            message=(
                                f"Duplicate top-level class '{node.name}' "
                                f"(first defined at line {seen_defs[node.name]})"
                            ),
                            line=node.lineno,
                        )
                    )
                seen_defs[node.name] = node.lineno

        sigs_by_file[rel] = file_sigs

        # Discover direct internal imports to inspect their exports & signatures
        if rel in files_to_parse:
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        tgt = py_index.get(alias.name)
                        if tgt and tgt not in seen:
                            queue.append(tgt)
                elif isinstance(node, ast.ImportFrom):
                    tgt = _resolve_py_import(rel, node.module, node.level, py_index)
                    if tgt and tgt not in seen:
                        queue.append(tgt)

    # Verify cross-file imports & call-site signature contracts in cone files
    for rel in py_cone_files:
        tree = parsed_trees.get(rel)
        if tree is None:
            continue

        # Local symbol binding map: local_name -> (target_file, target_symbol)
        func_bindings: dict[str, tuple[str, str]] = {
            name: (rel, name) for name in sigs_by_file.get(rel, {})
        }
        mod_bindings: dict[str, str] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    tgt = py_index.get(alias.name)
                    if tgt:
                        local_mod = alias.asname or alias.name.split(".")[0]
                        if alias.asname or "." not in alias.name:
                            mod_bindings[local_mod] = tgt
            elif isinstance(node, ast.ImportFrom):
                tgt = _resolve_py_import(rel, node.module, node.level, py_index)
                if not tgt:
                    continue
                tgt_exports = exports_by_file.get(tgt, set())
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    # Check if importing a submodule of a package
                    sub_mod = f"{node.module}.{alias.name}" if node.module else alias.name
                    sub_tgt = _resolve_py_import(rel, sub_mod, node.level, py_index)
                    if sub_tgt is not None:
                        mod_bindings[local_name] = sub_tgt
                        continue
                    if tgt in parsed_trees and alias.name not in tgt_exports:
                        stage2.append(
                            SemanticViolation(
                                stage="cross_file_imports",
                                severity="ERROR",
                                file_path=rel,
                                symbol=alias.name,
                                message=(
                                    f"Broken import: '{alias.name}' is not defined/exported in '{tgt}'"
                                ),
                                line=node.lineno,
                            )
                        )
                    elif alias.name in sigs_by_file.get(tgt, {}):
                        func_bindings[local_name] = (tgt, alias.name)

        # Check all call sites in this file
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target_sig: _PyFuncSig | None = None
            if isinstance(node.func, ast.Name):
                binding = func_bindings.get(node.func.id)
                if binding is not None:
                    target_sig = sigs_by_file.get(binding[0], {}).get(binding[1])
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                mod_file = mod_bindings.get(node.func.value.id)
                if mod_file is not None:
                    target_sig = sigs_by_file.get(mod_file, {}).get(node.func.attr)

            if target_sig is None:
                continue

            has_starred = any(isinstance(a, ast.Starred) for a in node.args)
            has_double_star = any(kw.arg is None for kw in node.keywords)
            n_pos = len(node.args)
            passed_kw_names = [kw.arg for kw in node.keywords if kw.arg is not None]

            # 1. Unknown keyword argument check
            if not target_sig.has_kwarg:
                for kw_name in passed_kw_names:
                    if kw_name not in target_sig.valid_kw_names:
                        stage1.append(
                            SemanticViolation(
                                stage="signature_contract",
                                severity="ERROR",
                                file_path=rel,
                                symbol=target_sig.name,
                                message=(
                                    f"Call to '{target_sig.name}' (defined in {target_sig.file_path}) "
                                    f"passes unknown keyword argument '{kw_name}'; "
                                    f"valid params: {sorted(target_sig.valid_kw_names)}"
                                ),
                                line=node.lineno,
                            )
                        )

            # 2. Duplicate positional + keyword argument check
            if not has_starred:
                all_pos_names = target_sig.posonly_names + target_sig.arg_names
                supplied_pos = set(all_pos_names[:n_pos])
                for kw_name in passed_kw_names:
                    if kw_name in supplied_pos:
                        stage1.append(
                            SemanticViolation(
                                stage="signature_contract",
                                severity="ERROR",
                                file_path=rel,
                                symbol=target_sig.name,
                                message=(
                                    f"Call to '{target_sig.name}' passes multiple values "
                                    f"for argument '{kw_name}'"
                                ),
                                line=node.lineno,
                            )
                        )

            # 3. Too many positional arguments
            if not has_starred and target_sig.max_pos_count is not None:
                if n_pos > target_sig.max_pos_count:
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=target_sig.name,
                            message=(
                                f"Call to '{target_sig.name}' passes {n_pos} positional args, "
                                f"but signature accepts at most {target_sig.max_pos_count}"
                            ),
                            line=node.lineno,
                        )
                    )

            # 4. Missing required positional or keyword-only arguments
            if not has_starred and not has_double_star:
                all_pos_names = target_sig.posonly_names + target_sig.arg_names
                req_pos_names = all_pos_names[: target_sig.required_pos_count]
                passed_kw_set = set(passed_kw_names)
                missing_pos = [
                    p
                    for idx, p in enumerate(req_pos_names)
                    if idx >= n_pos and p not in passed_kw_set
                ]
                missing_kwonly = sorted(target_sig.required_kwonly - passed_kw_set)
                if missing_pos or missing_kwonly:
                    missing_all = missing_pos + missing_kwonly
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=target_sig.name,
                            message=(
                                f"Call to '{target_sig.name}' is missing required argument(s): "
                                f"{', '.join(missing_all)}"
                            ),
                            line=node.lineno,
                        )
                    )

        # Static unresolved/deleted callee check (same-file bare & mod.attr calls)
        stage1.extend(
            _check_py_unresolved_calls(rel, tree, mod_bindings, exports_by_file, parsed_trees)
        )

    return stage1, stage2


# ---------------------------------------------------------------------------
# TypeScript / JS polyglot verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _TsFuncSig:
    name: str
    file_path: str
    line: int
    min_args: int
    max_args: int | None
    destructured_obj_keys: dict[int, frozenset[str]]


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(text):
                i += 1
                buf.append(text[i])
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            buf.append(ch)
        elif ch in "([{<":
            depth += 1
            buf.append(ch)
        elif ch in ")]}>":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_ts_func_sig(name: str, params_raw: str, rel_path: str, line: int) -> _TsFuncSig:
    params = _split_top_level_commas(params_raw)
    min_args = 0
    has_rest = False
    destructured: dict[int, frozenset[str]] = {}
    for idx, p in enumerate(params):
        p_strip = p.strip()
        if p_strip.startswith("..."):
            has_rest = True
            continue
        if p_strip.startswith("{"):
            # Extract destructured keys before matching '}'
            end_brace = p_strip.find("}")
            if end_brace > 0:
                inner = p_strip[1:end_brace]
                keys: set[str] = set()
                has_obj_rest = False
                for item in _split_top_level_commas(inner):
                    item_s = item.strip()
                    if item_s.startswith("..."):
                        has_obj_rest = True
                        continue
                    key_tok = re.split(r"[:=\s]", item_s, maxsplit=1)[0].strip()
                    if key_tok and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", key_tok):
                        keys.add(key_tok)
                if keys and not has_obj_rest:
                    destructured[idx] = frozenset(keys)
        # Optional if has '?' before ':' or has '=' default
        head = p_strip.split(":", 1)[0]
        is_optional = ("=" in p_strip) or head.rstrip().endswith("?")
        if not is_optional:
            min_args += 1
    max_args = None if has_rest else len(params)
    return _TsFuncSig(
        name=name,
        file_path=rel_path,
        line=line,
        min_args=min_args,
        max_args=max_args,
        destructured_obj_keys=destructured,
    )


def _extract_ts_file_info(rel_path: str, source: str) -> tuple[set[str], dict[str, _TsFuncSig], list[SemanticViolation]]:
    exports: set[str] = set()
    sigs: dict[str, _TsFuncSig] = {}
    violations: list[SemanticViolation] = []
    seen_decls: dict[str, int] = {}

    for lineno, line in enumerate(source.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("*"):
            continue
        # Only inspect top-level (no leading indentation)
        if line[0].isspace():
            continue

        m_fn = _TS_FUNC_DECL_RE.match(line)
        if m_fn:
            fname = m_fn.group(1)
            params_raw = m_fn.group(2)
            # Ignore ambient overload signatures ending with ';'
            if not stripped.endswith(";"):
                if fname in seen_decls:
                    violations.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel_path,
                            symbol=fname,
                            message=f"Duplicate top-level TS/JS function '{fname}' (first at line {seen_decls[fname]})",
                            line=lineno,
                        )
                    )
                seen_decls[fname] = lineno
                sigs[fname] = _parse_ts_func_sig(fname, params_raw, rel_path, lineno)
            if line.startswith("export"):
                exports.add(fname)
            continue

        m_cls = _TS_CLASS_DECL_RE.match(line)
        if m_cls:
            cname = m_cls.group(1)
            if cname in seen_decls:
                violations.append(
                    SemanticViolation(
                        stage="symbol_binding",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=cname,
                        message=f"Duplicate top-level TS/JS class '{cname}' (first at line {seen_decls[cname]})",
                        line=lineno,
                    )
                )
            seen_decls[cname] = lineno
            if line.startswith("export"):
                exports.add(cname)
            continue

        m_var = _TS_VAR_DECL_RE.match(line)
        if m_var:
            vname = m_var.group(1)
            if vname in seen_decls:
                violations.append(
                    SemanticViolation(
                        stage="symbol_binding",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=vname,
                        message=f"Duplicate top-level TS/JS binding '{vname}' (first at line {seen_decls[vname]})",
                        line=lineno,
                    )
                )
            seen_decls[vname] = lineno
            m_arrow = _TS_ARROW_DECL_RE.match(line)
            if m_arrow:
                sigs[vname] = _parse_ts_func_sig(vname, m_arrow.group(2), rel_path, lineno)
            if line.startswith("export"):
                exports.add(vname)
            continue

        m_type = _TS_TYPE_DECL_RE.match(line)
        if m_type:
            tname = m_type.group(1)
            if tname in seen_decls:
                violations.append(
                    SemanticViolation(
                        stage="symbol_binding",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=tname,
                        message=f"Duplicate top-level TS/JS type/interface/enum '{tname}' (first at line {seen_decls[tname]})",
                        line=lineno,
                    )
                )
            seen_decls[tname] = lineno
            if line.startswith("export"):
                exports.add(tname)
            continue

        m_named = _TS_EXPORT_NAMED_RE.match(line)
        if m_named:
            for item in m_named.group(1).split(","):
                item_s = item.strip()
                if not item_s:
                    continue
                if " as " in item_s:
                    exports.add(item_s.split(" as ", 1)[1].strip())
                else:
                    exports.add(item_s)

    return exports, sigs, violations


def _extract_obj_literal_keys(arg_text: str) -> set[str] | None:
    s = arg_text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    inner = s[1:-1].strip()
    if not inner:
        return set()
    keys: set[str] = set()
    for part in _split_top_level_commas(inner):
        p = part.strip()
        if p.startswith("..."):
            return None  # spread present, cannot statically reject keys
        key = re.split(r"[:\s]", p, maxsplit=1)[0].strip().strip("'\"")
        if key and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", key):
            keys.add(key)
    return keys


def _verify_ts_cone(
    repo_root: Path,
    ts_cone_files: Sequence[str],
    all_file_set: set[str],
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    exports_by_file: dict[str, set[str]] = {}
    sigs_by_file: dict[str, dict[str, _TsFuncSig]] = {}
    sources: dict[str, str] = {}

    files_to_scan: set[str] = set(ts_cone_files)
    queue: list[str] = list(ts_cone_files)
    seen: set[str] = set()

    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        full = repo_root / rel
        if not full.is_file():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        sources[rel] = src
        if rel in files_to_scan:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
            delim_viols = _scan_balanced_delimiters(rel, src, lang="typescript")
            if delim_viols:
                stage1.extend(delim_viols)
                continue
        exports, sigs, decl_viols = _extract_ts_file_info(rel, src)
        exports_by_file[rel] = exports
        sigs_by_file[rel] = sigs
        if rel in files_to_scan:
            stage1.extend(decl_viols)
            for m in _TS_IMPORT_FROM_RE.finditer(src):
                tgt = _resolve_ts_specifier(rel, m.group(2), all_file_set)
                if tgt and tgt not in seen:
                    queue.append(tgt)

    for rel in ts_cone_files:
        src = sources.get(rel)
        if src is None:
            continue
        stripped_src = _strip_comments_and_strings(src, lang="typescript")
        bindings: dict[str, _TsFuncSig] = dict(sigs_by_file.get(rel, {}))
        ns_bindings: dict[str, str] = {}  # namespace alias -> target file

        for m in _TS_IMPORT_FROM_RE.finditer(src):
            clause = m.group(1).strip()
            spec = m.group(2).strip()
            tgt = _resolve_ts_specifier(rel, spec, all_file_set)
            if not tgt or tgt not in exports_by_file:
                continue
            lineno = src[: m.start()].count("\n") + 1
            ns_m = re.match(r"^\*\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*)$", clause)
            if ns_m:
                ns_bindings[ns_m.group(1)] = tgt
                continue
            brace_m = re.search(r"\{([^}]+)\}", clause)
            if brace_m:
                for item in brace_m.group(1).split(","):
                    item_s = item.strip()
                    if not item_s:
                        continue
                    item_s = re.sub(r"^type\s+", "", item_s)
                    if " as " in item_s:
                        orig, alias = [p.strip() for p in item_s.split(" as ", 1)]
                    else:
                        orig = alias = item_s
                    if orig not in exports_by_file[tgt]:
                        stage2.append(
                            SemanticViolation(
                                stage="cross_file_imports",
                                severity="ERROR",
                                file_path=rel,
                                symbol=orig,
                                message=f"Broken TS/JS import: '{orig}' is not exported by '{tgt}'",
                                line=lineno,
                            )
                        )
                    elif orig in sigs_by_file.get(tgt, {}):
                        bindings[alias] = sigs_by_file[tgt][orig]

        def _check_ts_call_args(sig: _TsFuncSig, m_end: int, lineno: int) -> None:
            arg_start = m_end
            close_pos = _find_matching_delim(stripped_src, arg_start - 1, "(", ")")
            if close_pos == -1:
                return
            args_str = src[arg_start:close_pos]
            args = _split_top_level_commas(args_str)
            has_spread = any(a.strip().startswith("...") for a in args)
            if not has_spread:
                if len(args) < sig.min_args:
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=sig.name,
                            message=(
                                f"TS/JS call to '{sig.name}' passes {len(args)} arg(s), "
                                f"expected at least {sig.min_args}"
                            ),
                            line=lineno,
                        )
                    )
                elif sig.max_args is not None and len(args) > sig.max_args:
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=sig.name,
                            message=(
                                f"TS/JS call to '{sig.name}' passes {len(args)} arg(s), "
                                f"expected at most {sig.max_args}"
                            ),
                            line=lineno,
                        )
                    )
            for idx, allowed_keys in sig.destructured_obj_keys.items():
                if idx < len(args):
                    passed_keys = _extract_obj_literal_keys(args[idx])
                    if passed_keys is not None:
                        unknown = sorted(passed_keys - allowed_keys)
                        if unknown:
                            stage1.append(
                                SemanticViolation(
                                    stage="signature_contract",
                                    severity="ERROR",
                                    file_path=rel,
                                    symbol=sig.name,
                                    message=(
                                        f"TS/JS call to '{sig.name}' passes unknown option key(s) "
                                        f"{unknown}; expected subset of {sorted(allowed_keys)}"
                                    ),
                                    line=lineno,
                                )
                            )

        # Check namespace-qualified calls: api.foo(...)
        for ns_alias, tgt in ns_bindings.items():
            ns_call_re = re.compile(rf"\b{re.escape(ns_alias)}\s*\.\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
            for m in ns_call_re.finditer(stripped_src):
                member = m.group(1)
                lineno = stripped_src[: m.start()].count("\n") + 1
                if member not in exports_by_file.get(tgt, set()):
                    stage1.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=rel,
                            symbol=member,
                            message=(
                                f"TS/JS call to deleted/missing member '{ns_alias}.{member}' "
                                f"(not exported by '{tgt}')"
                            ),
                            line=lineno,
                        )
                    )
                elif member in sigs_by_file.get(tgt, {}):
                    _check_ts_call_args(sigs_by_file[tgt][member], m.end(), lineno)

        # Check direct call sites for bound functions (ignoring comments/strings)
        for local_name, sig in bindings.items():
            call_re = re.compile(rf"(?<!function\s)(?<!\.)\b{re.escape(local_name)}\s*\(")
            for m in call_re.finditer(stripped_src):
                lineno = stripped_src[: m.start()].count("\n") + 1
                # Skip declaration line itself
                if rel == sig.file_path and lineno == sig.line:
                    continue
                _check_ts_call_args(sig, m.end(), lineno)

    return stage1, stage2


# ---------------------------------------------------------------------------
# Rust & Go polyglot verification
# ---------------------------------------------------------------------------


def _verify_rust_cone(
    repo_root: Path,
    rs_cone_files: Sequence[str],
    all_file_set: set[str],
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    pub_symbols: dict[str, set[str]] = {}
    fn_arities: dict[str, dict[str, tuple[int, int]]] = {}  # file -> {fn_name: (arity, line)}
    sources: dict[str, str] = {}
    stripped_sources: dict[str, str] = {}

    files_to_scan: set[str] = set(rs_cone_files)
    queue: list[str] = list(rs_cone_files)
    seen: set[str] = set()

    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        full = repo_root / rel
        if not full.is_file():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        sources[rel] = src
        stripped_src = _strip_comments_and_strings(src, lang="rust")
        stripped_sources[rel] = stripped_src
        if rel in files_to_scan:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
            delim_viols = _scan_balanced_delimiters(rel, src, lang="rust")
            if delim_viols:
                stage1.extend(delim_viols)
                continue

        pubs: set[str] = set()
        arities: dict[str, tuple[int, int]] = {}
        seen_top: dict[str, int] = {}
        brace_depth = 0
        for lineno, (orig_line, clean_line) in enumerate(
            zip(src.splitlines(), stripped_src.splitlines()), start=1
        ):
            if brace_depth == 0:
                m_fn = _RS_FN_DECL_RE.match(orig_line)
                if m_fn:
                    fname = m_fn.group(1)
                    params = [
                        p.strip()
                        for p in _split_top_level_commas(m_fn.group(2))
                        if p.strip()
                        and not re.match(r"^(?:&(?:'[A-Za-z_]+\s+)?(?:mut\s+)?)?self\b", p.strip())
                    ]
                    if fname in seen_top and rel in files_to_scan:
                        stage1.append(
                            SemanticViolation(
                                stage="symbol_binding",
                                severity="ERROR",
                                file_path=rel,
                                symbol=fname,
                                message=f"Duplicate top-level Rust fn '{fname}' (first at line {seen_top[fname]})",
                                line=lineno,
                            )
                        )
                    seen_top[fname] = lineno
                    arities[fname] = (len(params), lineno)
                    if orig_line.startswith("pub"):
                        pubs.add(fname)
                else:
                    m_item = _RS_ITEM_DECL_RE.match(orig_line)
                    if m_item:
                        iname = m_item.group(2)
                        if iname in seen_top and rel in files_to_scan:
                            stage1.append(
                                SemanticViolation(
                                    stage="symbol_binding",
                                    severity="ERROR",
                                    file_path=rel,
                                    symbol=iname,
                                    message=f"Duplicate top-level Rust item '{iname}' (first at line {seen_top[iname]})",
                                    line=lineno,
                                )
                            )
                        seen_top[iname] = lineno
                        if orig_line.startswith("pub"):
                            pubs.add(iname)
            brace_depth += clean_line.count("{") - clean_line.count("}")
            if brace_depth < 0:
                brace_depth = 0

        pub_symbols[rel] = pubs
        fn_arities[rel] = arities

        # Enqueue direct forward internal imports (use crate::... and mod ...;)
        if rel in files_to_scan:
            for m_use in re.finditer(r"(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", stripped_src):
                use_deps, _ = _extract_rs_use_targets(rel, m_use.group(1), all_file_set)
                for tgt in use_deps:
                    if tgt not in seen:
                        queue.append(tgt)
            for clean_line in stripped_src.splitlines():
                m_mod = _RS_MOD_DECL_RE.match(clean_line)
                if m_mod:
                    tgt = _resolve_rs_mod_path(rel, [m_mod.group(1)], all_file_set)
                    if tgt and tgt not in seen:
                        queue.append(tgt)

    # Check use crate::... imports and call-site arities in cone files
    for rel in rs_cone_files:
        if rel not in fn_arities:
            continue
        src = sources[rel]
        stripped_src = stripped_sources[rel]
        bound_arities: dict[str, tuple[str, str, int, int]] = {
            fname: (rel, fname, arity, decl_line)
            for fname, (arity, decl_line) in fn_arities[rel].items()
        }
        mod_aliases: dict[str, str] = {}  # local module alias -> target file

        for m_use in re.finditer(r"(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", stripped_src):
            lineno = stripped_src[: m_use.start()].count("\n") + 1
            if m_use.group(0).startswith("\n"):
                lineno += 1
            _deps, items = _extract_rs_use_targets(rel, m_use.group(1), all_file_set)
            for tgt, orig_sym, local_name in items:
                if orig_sym == "":
                    mod_aliases[local_name] = tgt
                    continue
                if tgt in pub_symbols:
                    if orig_sym not in pub_symbols[tgt]:
                        stage2.append(
                            SemanticViolation(
                                stage="cross_file_imports",
                                severity="ERROR",
                                file_path=rel,
                                symbol=orig_sym,
                                message=f"Broken Rust import: '{orig_sym}' is not pub in '{tgt}'",
                                line=lineno,
                            )
                        )
                    elif orig_sym in fn_arities.get(tgt, {}):
                        a, dl = fn_arities[tgt][orig_sym]
                        bound_arities[local_name] = (tgt, orig_sym, a, dl)

        def _check_rs_call(decl_file: str, orig_name: str, expected_arity: int, decl_line: int, m_end: int, lineno: int) -> None:
            if rel == decl_file and lineno == decl_line:
                return
            close_pos = _find_matching_delim(stripped_src, m_end - 1, "(", ")")
            if close_pos == -1:
                return
            args = _split_top_level_commas(src[m_end:close_pos])
            if len(args) != expected_arity:
                stage1.append(
                    SemanticViolation(
                        stage="signature_contract",
                        severity="ERROR",
                        file_path=rel,
                        symbol=orig_name,
                        message=(
                            f"Rust call to '{orig_name}' passes {len(args)} arg(s), "
                            f"expected {expected_arity}"
                        ),
                        line=lineno,
                    )
                )

        # Qualified calls: mod::fn(...) and crate::mod::fn(...)
        for m_qual in re.finditer(r"\b(crate::)?([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)::([A-Za-z_][A-Za-z0-9_]*)\s*\(", stripped_src):
            is_crate = bool(m_qual.group(1))
            mod_path = m_qual.group(2)
            sym = m_qual.group(3)
            lineno = stripped_src[: m_qual.start()].count("\n") + 1
            tgt: str | None = None
            if is_crate:
                tgt = _resolve_rs_mod_path(rel, mod_path.split("::"), all_file_set)
            elif mod_path in mod_aliases:
                tgt = mod_aliases[mod_path]
            else:
                tgt = _resolve_rs_mod_path(rel, mod_path.split("::"), all_file_set)
            if tgt and tgt in pub_symbols:
                if sym not in pub_symbols[tgt]:
                    stage1.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=rel,
                            symbol=sym,
                            message=f"Rust call to deleted/missing symbol '{mod_path}::{sym}' (not pub in '{tgt}')",
                            line=lineno,
                        )
                    )
                elif sym in fn_arities.get(tgt, {}):
                    a, dl = fn_arities[tgt][sym]
                    _check_rs_call(tgt, sym, a, dl, m_qual.end(), lineno)

        # Unqualified bound calls (ignoring comments/strings and qualified calls `::fn(`)
        for local_name, (decl_file, orig_name, expected_arity, decl_line) in bound_arities.items():
            call_re = re.compile(rf"(?<!fn\s)(?<!\.)(?<!::)\b{re.escape(local_name)}\s*\(")
            for m in call_re.finditer(stripped_src):
                lineno = stripped_src[: m.start()].count("\n") + 1
                _check_rs_call(decl_file, orig_name, expected_arity, decl_line, m.end(), lineno)

    return stage1, stage2


def _parse_go_param_arity(params_raw: str) -> tuple[int, int | None]:
    parts = _split_top_level_commas(params_raw)
    if not parts:
        return 0, 0
    is_variadic = any("..." in p for p in parts)
    count = len(parts)
    min_args = max(0, count - 1) if is_variadic else count
    max_args = None if is_variadic else count
    return min_args, max_args


def _verify_go_cone(
    repo_root: Path,
    go_cone_files: Sequence[str],
    all_file_set: set[str] | None = None,
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    go_mod_prefix = _read_go_module_prefix(repo_root)
    sources: dict[str, str] = {}
    stripped_sources: dict[str, str] = {}
    pkg_funcs: dict[str, dict[str, tuple[str, int, int | None, int]]] = {}
    pkg_symbols: dict[str, set[str]] = {}
    pkg_seen: dict[str, dict[str, tuple[str, int]]] = {}

    files_to_scan: set[str] = set(go_cone_files)
    queue: list[str] = list(go_cone_files)
    seen: set[str] = set()
    known_files = set(all_file_set) if all_file_set is not None else set(go_cone_files)

    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        full = repo_root / rel
        if not full.is_file():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        sources[rel] = src
        stripped_src = _strip_comments_and_strings(src, lang="go")
        stripped_sources[rel] = stripped_src
        if rel in files_to_scan:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
            delim_viols = _scan_balanced_delimiters(rel, src, lang="go")
            if delim_viols:
                stage1.extend(delim_viols)
                continue

        pkg_dir = posixpath.dirname(rel)
        seen_map = pkg_seen.setdefault(pkg_dir, {})
        func_map = pkg_funcs.setdefault(pkg_dir, {})
        sym_set = pkg_symbols.setdefault(pkg_dir, set())

        lines = src.splitlines()
        in_const_var_block = False
        for lineno, line in enumerate(lines, start=1):
            stripped_line = line.strip()
            if in_const_var_block:
                if stripped_line.startswith(")"):
                    in_const_var_block = False
                    continue
                if stripped_line and not stripped_line.startswith("//"):
                    m_blk = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\b", stripped_line)
                    if m_blk:
                        vname = m_blk.group(1)
                        if vname != "_":
                            sym_set.add(vname)
                            if vname in seen_map and rel in files_to_scan:
                                prev_file, prev_line = seen_map[vname]
                                stage1.append(
                                    SemanticViolation(
                                        stage="symbol_binding",
                                        severity="ERROR",
                                        file_path=rel,
                                        symbol=vname,
                                        message=f"Duplicate Go const/var '{vname}' (first in {prev_file}:{prev_line})",
                                        line=lineno,
                                    )
                                )
                            seen_map[vname] = (rel, lineno)
                continue
            if not line or line[0].isspace():
                continue
            if re.match(r"^(?:const|var)\s*\(", stripped_line):
                if ")" not in stripped_line:
                    in_const_var_block = True
                continue
            m_fn = _GO_FUNC_DECL_RE.match(line)
            if m_fn:
                fname = m_fn.group(1)
                if fname != "_":
                    sym_set.add(fname)
                if fname != "init" and fname != "_" and fname in seen_map and rel in files_to_scan:
                    prev_file, prev_line = seen_map[fname]
                    stage1.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel,
                            symbol=fname,
                            message=f"Duplicate Go func '{fname}' (first in {prev_file}:{prev_line})",
                            line=lineno,
                        )
                    )
                if fname != "init" and fname != "_":
                    seen_map[fname] = (rel, lineno)
                min_a, max_a = _parse_go_param_arity(m_fn.group(2))
                func_map[fname] = (rel, min_a, max_a, lineno)
                continue
            m_type = _GO_TYPE_DECL_RE.match(line)
            if m_type:
                tname = m_type.group(1)
                sym_set.add(tname)
                if tname in seen_map and rel in files_to_scan:
                    prev_file, prev_line = seen_map[tname]
                    stage1.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel,
                            symbol=tname,
                            message=f"Duplicate Go type '{tname}' (first in {prev_file}:{prev_line})",
                            line=lineno,
                        )
                    )
                seen_map[tname] = (rel, lineno)
                continue
            m_vc = _GO_VAR_CONST_RE.match(line)
            if m_vc:
                vname = m_vc.group(1)
                if vname != "_":
                    sym_set.add(vname)
                    if vname in seen_map and rel in files_to_scan:
                        prev_file, prev_line = seen_map[vname]
                        stage1.append(
                            SemanticViolation(
                                stage="symbol_binding",
                                severity="ERROR",
                                file_path=rel,
                                symbol=vname,
                                message=f"Duplicate Go const/var '{vname}' (first in {prev_file}:{prev_line})",
                                line=lineno,
                            )
                        )
                    seen_map[vname] = (rel, lineno)

        # Enqueue imported internal Go package files
        if rel in files_to_scan and go_mod_prefix:
            for _alias, imp_path in _extract_go_imports_from_source(src):
                imp_dir = _resolve_go_import_dir(imp_path, go_mod_prefix)
                if imp_dir is not None:
                    for other in known_files:
                        if other.endswith(".go") and posixpath.dirname(other) == imp_dir and other not in seen:
                            queue.append(other)

    # Check call-site arity & deleted callee within same Go package AND imported internal packages
    for rel in go_cone_files:
        src = sources.get(rel)
        stripped_src = stripped_sources.get(rel)
        if src is None or stripped_src is None:
            continue
        pkg_dir = posixpath.dirname(rel)
        func_map = pkg_funcs.get(pkg_dir, {})

        def _check_go_call(fname: str, decl_file: str, min_a: int, max_a: int | None, decl_line: int, m_end: int, lineno: int) -> None:
            if rel == decl_file and lineno == decl_line:
                return
            close_pos = _find_matching_delim(stripped_src, m_end - 1, "(", ")")
            if close_pos == -1:
                return
            args = _split_top_level_commas(src[m_end:close_pos])
            if len(args) < min_a or (max_a is not None and len(args) > max_a):
                stage1.append(
                    SemanticViolation(
                        stage="signature_contract",
                        severity="ERROR",
                        file_path=rel,
                        symbol=fname,
                        message=(
                            f"Go call to '{fname}' passes {len(args)} arg(s), "
                            f"expected {min_a}"
                            + (f"..{max_a}" if max_a != min_a else "")
                        ),
                        line=lineno,
                    )
                )

        # Same-package bare calls (ignoring comments/strings)
        for fname, (decl_file, min_a, max_a, decl_line) in func_map.items():
            call_re = re.compile(rf"(?<!func\s)(?<!\.)\b{re.escape(fname)}\s*\(")
            for m in call_re.finditer(stripped_src):
                lineno = stripped_src[: m.start()].count("\n") + 1
                _check_go_call(fname, decl_file, min_a, max_a, decl_line, m.end(), lineno)

        # Imported-package qualified calls: pkg.Foo(...)
        if go_mod_prefix:
            pkg_aliases: dict[str, str] = {}
            for alias, imp_path in _extract_go_imports_from_source(src):
                imp_dir = _resolve_go_import_dir(imp_path, go_mod_prefix)
                if imp_dir is None or alias == "_":
                    continue
                local_pkg = alias if alias and alias != "." else posixpath.basename(imp_path)
                if local_pkg:
                    pkg_aliases[local_pkg] = imp_dir
            for local_pkg, target_dir in pkg_aliases.items():
                if target_dir not in pkg_symbols:
                    continue
                q_re = re.compile(rf"\b{re.escape(local_pkg)}\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")
                for m in q_re.finditer(stripped_src):
                    sym = m.group(1)
                    lineno = stripped_src[: m.start()].count("\n") + 1
                    if sym not in pkg_symbols[target_dir]:
                        stage1.append(
                            SemanticViolation(
                                stage="deleted_callee",
                                severity="ERROR",
                                file_path=rel,
                                symbol=sym,
                                message=(
                                    f"Go call to deleted/missing symbol '{local_pkg}.{sym}' "
                                    f"(not defined in package '{target_dir}')"
                                ),
                                line=lineno,
                            )
                        )
                    elif sym in pkg_funcs.get(target_dir, {}):
                        decl_file, min_a, max_a, decl_line = pkg_funcs[target_dir][sym]
                        _check_go_call(sym, decl_file, min_a, max_a, decl_line, m.end(), lineno)

    return stage1, stage2


# ---------------------------------------------------------------------------
# Polyglot Top-Level Semantic Segmentation (for 3-way AST merge & clobber check)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SemanticSegment:
    kind: str  # "header" | "import" | "decl" | "other"
    key: str
    text: str


def _segment_python(source: str) -> list[_SemanticSegment] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    lines = source.splitlines(keepends=True)
    segments: list[_SemanticSegment] = []
    other_idx = 0
    for idx, node in enumerate(tree.body):
        start_line = node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            start_line = min(d.lineno for d in node.decorator_list)
        end_line = node.end_lineno or node.lineno
        text = "".join(lines[start_line - 1 : end_line]).rstrip("\r\n")
        if (
            idx == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            segments.append(_SemanticSegment("header", "__docstring__", text))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            segments.append(_SemanticSegment("decl", f"fn:{node.name}", text))
        elif isinstance(node, ast.ClassDef):
            segments.append(_SemanticSegment("decl", f"cls:{node.name}", text))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            segments.append(_SemanticSegment("decl", f"var:{node.targets[0].id}", text))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            segments.append(_SemanticSegment("decl", f"var:{node.target.id}", text))
        else:
            other_idx += 1
            segments.append(_SemanticSegment("other", f"other:{other_idx}", text))
    return segments


def _norm_rs_impl_key(header_line: str) -> str | None:
    """Normalize a Rust ``impl ...`` header line into ``impl:<target>``."""
    s = header_line.strip()
    if s.startswith("unsafe "):
        s = s[len("unsafe ") :].strip()
    if not re.match(r"^impl(?:\s*<|\s+)", s):
        return None
    rest = s[len("impl") :].strip()
    # Strip optional leading generic param list `impl<T: Clone>`
    if rest.startswith("<"):
        depth = 0
        end_idx = -1
        for idx, ch in enumerate(rest):
            if ch == "<":
                depth += 1
            elif ch == ">":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        if end_idx != -1:
            rest = rest[end_idx + 1 :].strip()
    # Truncate at `{` or ` where `
    brace_idx = rest.find("{")
    if brace_idx != -1:
        rest = rest[:brace_idx].strip()
    where_m = re.search(r"\bwhere\b", rest)
    if where_m:
        rest = rest[: where_m.start()].strip()
    rest = re.sub(r"\s+", " ", rest)
    return f"impl:{rest}" if rest else None


def _extract_go_receiver_type(recv: str) -> str:
    """Extract normalized receiver type name from Go method receiver spec."""
    tokens = recv.strip().split()
    if not tokens:
        return ""
    type_tok = tokens[-1].lstrip("*")
    # Strip generic type params like `Set[T]`
    bracket_idx = type_tok.find("[")
    if bracket_idx != -1:
        type_tok = type_tok[:bracket_idx]
    return type_tok.strip()


def _segment_brace_lang(source: str, *, lang: str) -> list[_SemanticSegment]:
    """Segment TS/JS, Rust, or Go into top-level imports and named declarations."""
    lines = source.splitlines()
    stripped_full = _strip_comments_and_strings(source, lang=lang)
    stripped_lines = stripped_full.splitlines()
    segments: list[_SemanticSegment] = []
    i = 0
    n = len(lines)
    other_idx = 0

    def _line_deltas(idx: int) -> tuple[int, int, int]:
        cl = stripped_lines[idx] if idx < len(stripped_lines) else ""
        return (
            cl.count("{") - cl.count("}"),
            cl.count("(") - cl.count(")"),
            cl.count("[") - cl.count("]"),
        )

    def _collect_block(start: int, *, wait_semicolon: bool = False) -> tuple[str, int]:
        buf = [lines[start]]
        db, dp, ds = _line_deltas(start)
        j = start + 1
        while j < n:
            if db > 0 or dp > 0 or ds > 0:
                buf.append(lines[j])
                b2, p2, s2 = _line_deltas(j)
                db += b2
                dp += p2
                ds += s2
                j += 1
                continue
            if wait_semicolon and not stripped_lines[j - 1].rstrip().endswith(";"):
                buf.append(lines[j])
                b2, p2, s2 = _line_deltas(j)
                db += b2
                dp += p2
                ds += s2
                j += 1
                continue
            break
        return "\n".join(buf), j

    def _is_leading_meta(idx: int) -> tuple[bool, int]:
        """If ``lines[idx]`` starts an attribute/decorator/doc-comment, return (True, next_idx)."""
        st = lines[idx].strip()
        if not st:
            return False, idx
        if lang == "rust":
            if st.startswith("#[") or st.startswith("#!["):
                db, dp, ds = _line_deltas(idx)
                j = idx + 1
                while j < n and (db > 0 or dp > 0 or ds > 0):
                    b2, p2, s2 = _line_deltas(j)
                    db += b2
                    dp += p2
                    ds += s2
                    j += 1
                return True, j
            if st.startswith("///") or st.startswith("//!"):
                return True, idx + 1
        elif lang == "typescript":
            if st.startswith("@"):
                db, dp, ds = _line_deltas(idx)
                j = idx + 1
                while j < n and (db > 0 or dp > 0 or ds > 0):
                    b2, p2, s2 = _line_deltas(j)
                    db += b2
                    dp += p2
                    ds += s2
                    j += 1
                return True, j
            if st.startswith("/**"):
                j = idx
                while j < n and "*/" not in lines[j]:
                    j += 1
                return True, min(j + 1, n)
            if st.startswith("//"):
                return True, idx + 1
        elif lang == "go":
            if st.startswith("//"):
                return True, idx + 1
        return False, idx

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Go package header
        if lang == "go" and _GO_PKG_RE.match(line):
            segments.append(_SemanticSegment("header", "go:package", line))
            i += 1
            continue

        # Collect contiguous leading attributes / decorators / doc-comments
        lead_start = i
        lead_lines: list[str] = []
        cursor = i
        while cursor < n:
            is_meta, nxt = _is_leading_meta(cursor)
            if not is_meta:
                break
            lead_lines.extend(lines[cursor:nxt])
            cursor = nxt

        # If leading metadata is followed by EOF or blank line, emit as 'other'
        if lead_lines and (cursor >= n or not lines[cursor].strip()):
            other_idx += 1
            segments.append(_SemanticSegment("other", f"other:{other_idx}", "\n".join(lead_lines)))
            i = cursor
            continue

        decl_idx = cursor if lead_lines else i
        decl_line = lines[decl_idx]
        decl_stripped = decl_line.strip()

        # Imports (without attached leading attributes/doc-comments, or keep separate)
        if not lead_lines:
            if lang == "typescript" and (
                decl_stripped.startswith("import ") or decl_stripped.startswith("import{")
            ):
                # Multi-line import ends at semicolon or closing line with `from '...'`
                text, i = _collect_block(decl_idx, wait_semicolon=False)
                # If `from` wasn't seen yet and not a bare side-effect import, keep reading
                cl_joined = text
                while i < n and not re.search(r"""\bfrom\s+['"][^'"]+['"]""", cl_joined) and not re.match(r"""^import\s+['"][^'"]+['"]""", decl_stripped):
                    if cl_joined.rstrip().endswith(";"):
                        break
                    text += "\n" + lines[i]
                    cl_joined = text
                    i += 1
                segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
                continue
            if lang == "rust" and _RS_USE_START_RE.match(decl_line):
                text, i = _collect_block(decl_idx, wait_semicolon=True)
                segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
                continue
            if lang == "go" and decl_stripped.startswith("import "):
                text, i = _collect_block(decl_idx)
                segments.append(_SemanticSegment("import", f"imp:{text.strip()}", text))
                continue

        # Named declarations
        key: str | None = None
        if lang == "typescript":
            m = (
                _TS_FUNC_DECL_RE.match(decl_line)
                or _TS_CLASS_DECL_RE.match(decl_line)
                or _TS_VAR_DECL_RE.match(decl_line)
                or _TS_TYPE_DECL_RE.match(decl_line)
            )
            if m:
                key = f"decl:{m.group(1)}"
        elif lang == "rust":
            m_fn = _RS_FN_DECL_RE.match(decl_line)
            if m_fn:
                key = f"fn:{m_fn.group(1)}"
            else:
                m_it = _RS_ITEM_DECL_RE.match(decl_line)
                if m_it:
                    key = f"{m_it.group(1)}:{m_it.group(2)}"
                else:
                    impl_key = _norm_rs_impl_key(decl_line)
                    if impl_key:
                        key = impl_key
        elif lang == "go":
            m_fn = _GO_FUNC_DECL_RE.match(decl_line)
            if m_fn:
                key = f"fn:{m_fn.group(1)}"
            else:
                m_meth = _GO_METHOD_DECL_RE.match(decl_line)
                if m_meth:
                    recv_type = _extract_go_receiver_type(m_meth.group(1))
                    mname = m_meth.group(2)
                    key = f"meth:{recv_type}.{mname}" if recv_type else f"meth:{mname}"
                else:
                    m_ty = _GO_TYPE_DECL_RE.match(decl_line)
                    if m_ty:
                        key = f"decl:{m_ty.group(1)}"
                    else:
                        m_vc_blk = re.match(r"^(const|var)\s*\(", decl_stripped)
                        if m_vc_blk:
                            key = f"{m_vc_blk.group(1)}:block"
                        else:
                            m_vc = _GO_VAR_CONST_RE.match(decl_line)
                            if m_vc:
                                key = f"decl:{m_vc.group(1)}"

        # Disambiguate Rust impl blocks if a second impl appears later? No, keep key so 3-way merge matches same impl.
        # Disambiguate Go const/var blocks if multiple exist in same file.
        if lang == "go" and key in ("const:block", "var:block"):
            existing_count = sum(1 for s in segments if s.key.startswith(key))
            if existing_count > 0:
                key = f"{key}:{existing_count + 1}"

        # Collect declaration body
        decl_text, next_i = _collect_block(decl_idx)
        full_text = ("\n".join(lead_lines) + "\n" + decl_text) if lead_lines else decl_text
        i = next_i
        if key:
            segments.append(_SemanticSegment("decl", key, full_text))
        else:
            # If lead_lines were followed by something non-declaration (e.g. a Rust use), still check
            other_idx += 1
            segments.append(_SemanticSegment("other", f"other:{other_idx}", full_text))

    return segments


def _segment_source(rel_path: str, source: str) -> list[_SemanticSegment] | None:
    lang = _detect_lang(rel_path)
    if lang == "python":
        return _segment_python(source)
    if lang in ("typescript", "rust", "go"):
        if _scan_balanced_delimiters(rel_path, source, lang=lang):
            return None
        return _segment_brace_lang(source, lang=lang)
    return None


def _norm_body(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _extract_decl_map(rel_path: str, source: str) -> dict[str, str] | None:
    segs = _segment_source(rel_path, source)
    if segs is None:
        return None
    out: dict[str, str] = {}
    for seg in segs:
        if seg.kind == "decl":
            out[seg.key] = _norm_body(seg.text)
    return out


def _detect_member_indent(body_lines: Sequence[str], default: str = "    ") -> str:
    for line in body_lines:
        if line.strip():
            ws_len = len(line) - len(line.lstrip(" \t"))
            if ws_len > 0:
                return line[:ws_len]
    return default


def _split_py_class(text: str) -> tuple[str, list[_SemanticSegment], str] | None:
    """Split a Python class definition into ``(header, body_segments, indent)``."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.ClassDef):
        return None
    cls = tree.body[0]
    lines = text.splitlines()
    if not cls.body:
        return text, [], "    "
    first_stmt = cls.body[0]
    first_start = first_stmt.lineno
    if isinstance(first_stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and first_stmt.decorator_list:
        first_start = min(d.lineno for d in first_stmt.decorator_list)
    header = "\n".join(lines[: first_start - 1])
    body_lines = lines[first_start - 1 :]
    indent = _detect_member_indent(body_lines, "    ")

    segs: list[_SemanticSegment] = []
    other_idx = 0
    for idx, node in enumerate(cls.body):
        start_line = node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            start_line = min(d.lineno for d in node.decorator_list)
        end_line = node.end_lineno or node.lineno
        member_text = "\n".join(lines[start_line - 1 : end_line]).rstrip()
        if (
            idx == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            segs.append(_SemanticSegment("header", "__docstring__", member_text))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            segs.append(_SemanticSegment("decl", f"fn:{node.name}", member_text))
        elif isinstance(node, ast.ClassDef):
            segs.append(_SemanticSegment("decl", f"cls:{node.name}", member_text))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            segs.append(_SemanticSegment("decl", f"var:{node.targets[0].id}", member_text))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            segs.append(_SemanticSegment("decl", f"var:{node.target.id}", member_text))
        else:
            other_idx += 1
            segs.append(_SemanticSegment("other", f"other:{other_idx}", member_text))
    return header, segs, indent


def _detect_brace_container_mode(header: str, lang: str) -> tuple[str, str, str] | None:
    """Return ``(open_delim, close_delim, mode)`` if ``header`` is a mergeable container.

    ``mode`` is ``"comma"`` (comma-separated fields/variants) or ``"member"`` (lines/blocks).
    """
    # Strip leading attributes/decorators/comments to inspect the declaration keyword line
    decl_lines = [
        ln.strip()
        for ln in header.splitlines()
        if ln.strip()
        and not ln.strip().startswith(("//", "/*", "*", "#[", "#![", "@"))
    ]
    if not decl_lines:
        return None
    first = " ".join(decl_lines)
    if lang == "typescript":
        if re.search(r"\benum\s+[A-Za-z_$][A-Za-z0-9_$]*", first):
            return "{", "}", "comma"
        if re.search(r"\b(?:class|interface)\s+[A-Za-z_$][A-Za-z0-9_$]*", first):
            return "{", "}", "member"
    elif lang == "rust":
        if re.search(r"\b(?:struct|enum)\s+[A-Za-z_][A-Za-z0-9_]*", first):
            return "{", "}", "comma"
        if re.search(r"\b(?:impl|trait)\b", first):
            return "{", "}", "member"
    elif lang == "go":
        if re.search(r"\btype\s+[A-Za-z_][A-Za-z0-9_]*\s+(?:struct|interface)\b", first):
            return "{", "}", "member"
        if re.match(r"^(?:const|var)\s*\(", first):
            return "(", ")", "member"
    return None


def _split_brace_container(
    text: str, *, lang: str
) -> tuple[str, str, str, list[_SemanticSegment], str, str, bool] | None:
    """Split a brace/paren container into ``(header, open_d, close_d, members, indent, mode, trailing_comma)``."""
    stripped = _strip_comments_and_strings(text, lang=lang)
    # Find the opening delimiter matching the container kind
    first_brace = stripped.find("{")
    first_paren = stripped.find("(")
    # Check Go const/var block first
    probe_header = text[: first_paren + 1] if first_paren != -1 else text[: first_brace + 1] if first_brace != -1 else text
    info = _detect_brace_container_mode(probe_header, lang) if lang == "go" and first_paren != -1 and (first_brace == -1 or first_paren < first_brace) else None
    if info is None and first_brace != -1:
        info = _detect_brace_container_mode(text[:first_brace], lang)
    if info is None:
        return None
    open_d, close_d, mode = info
    open_pos = stripped.find(open_d)
    if open_pos == -1:
        return None
    close_pos = _find_matching_delim(stripped, open_pos, open_d, close_d)
    if close_pos == -1:
        return None

    header = text[:open_pos].rstrip()
    body = text[open_pos + 1 : close_pos]
    body_stripped = stripped[open_pos + 1 : close_pos]
    body_lines = body.splitlines()
    indent = _detect_member_indent(body_lines, "\t" if lang == "go" else "    ")

    segs: list[_SemanticSegment] = []
    other_idx = 0
    trailing_comma = False

    if mode == "comma":
        trailing_comma = body_stripped.rstrip().endswith(",")
        # Split body at top-level commas (respecting comments/strings/nesting)
        chunks: list[str] = []
        depth_b = depth_p = depth_s = depth_a = 0
        start = 0
        for idx, ch in enumerate(body_stripped):
            if ch == "{":
                depth_b += 1
            elif ch == "}":
                depth_b = max(0, depth_b - 1)
            elif ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
            elif ch == "[":
                depth_s += 1
            elif ch == "]":
                depth_s = max(0, depth_s - 1)
            elif ch == "<":
                depth_a += 1
            elif ch == ">":
                depth_a = max(0, depth_a - 1)
            elif ch == "," and depth_b == 0 and depth_p == 0 and depth_s == 0 and depth_a == 0:
                piece = body[start:idx].strip("\r\n")
                if piece.strip():
                    chunks.append(piece.rstrip())
                start = idx + 1
        tail = body[start:].strip("\r\n")
        if tail.strip():
            chunks.append(tail.rstrip())

        for chunk in chunks:
            # Find first non-meta line to extract member key
            non_meta = [
                ln.strip()
                for ln in chunk.splitlines()
                if ln.strip()
                and not ln.strip().startswith(("//", "/*", "*", "#[", "#![", "@"))
            ]
            key: str | None = None
            if non_meta:
                head_ln = non_meta[0]
                m_rust_field = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\b", head_ln)
                if m_rust_field:
                    key = f"mem:{m_rust_field.group(1)}"
            if key:
                segs.append(_SemanticSegment("decl", key, chunk))
            else:
                other_idx += 1
                segs.append(_SemanticSegment("other", f"other:{other_idx}", chunk))
    else:
        # "member" mode: line/block-delimited members (methods, fields, interface sigs, const/var entries)
        s_lines = body_stripped.splitlines()
        n = len(body_lines)
        i = 0

        def _deltas(idx: int) -> tuple[int, int, int]:
            cl = s_lines[idx] if idx < len(s_lines) else ""
            return (
                cl.count("{") - cl.count("}"),
                cl.count("(") - cl.count(")"),
                cl.count("[") - cl.count("]"),
            )

        def _is_meta(idx: int) -> tuple[bool, int]:
            st = body_lines[idx].strip()
            if not st:
                return False, idx
            if lang == "rust" and (st.startswith("#[") or st.startswith("#![") or st.startswith("///")):
                db, dp, ds = _deltas(idx)
                j = idx + 1
                while j < n and (db > 0 or dp > 0 or ds > 0):
                    b2, p2, s2 = _deltas(j)
                    db += b2
                    dp += p2
                    ds += s2
                    j += 1
                return True, j
            if lang == "typescript":
                if st.startswith("@"):
                    db, dp, ds = _deltas(idx)
                    j = idx + 1
                    while j < n and (db > 0 or dp > 0 or ds > 0):
                        b2, p2, s2 = _deltas(j)
                        db += b2
                        dp += p2
                        ds += s2
                        j += 1
                    return True, j
                if st.startswith("/**"):
                    j = idx
                    while j < n and "*/" not in body_lines[j]:
                        j += 1
                    return True, min(j + 1, n)
                if st.startswith("//"):
                    return True, idx + 1
            if lang == "go" and st.startswith("//"):
                return True, idx + 1
            return False, idx

        while i < n:
            if not body_lines[i].strip():
                i += 1
                continue
            lead_lines: list[str] = []
            cur = i
            while cur < n:
                is_m, nxt = _is_meta(cur)
                if not is_m:
                    break
                lead_lines.extend(body_lines[cur:nxt])
                cur = nxt
            if lead_lines and (cur >= n or not body_lines[cur].strip()):
                other_idx += 1
                segs.append(_SemanticSegment("other", f"other:{other_idx}", "\n".join(lead_lines).rstrip()))
                i = cur
                continue
            m_idx = cur if lead_lines else i
            m_line = body_lines[m_idx].strip()
            buf = [body_lines[m_idx]]
            db, dp, ds = _deltas(m_idx)
            j = m_idx + 1
            while j < n and (db > 0 or dp > 0 or ds > 0):
                buf.append(body_lines[j])
                b2, p2, s2 = _deltas(j)
                db += b2
                dp += p2
                ds += s2
                j += 1
            member_text = ("\n".join(lead_lines + buf)).rstrip()
            i = j

            key = None
            if lang == "rust":
                m_fn = re.match(
                    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*fn\s+([A-Za-z_][A-Za-z0-9_]*)\b",
                    m_line,
                )
                if m_fn:
                    key = f"fn:{m_fn.group(1)}"
                else:
                    m_it = re.match(
                        r"^(?:pub(?:\([^)]*\))?\s+)?(type|const)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
                        m_line,
                    )
                    if m_it:
                        key = f"{m_it.group(1)}:{m_it.group(2)}"
            elif lang == "typescript":
                if re.match(r"^(?:public\s+|private\s+|protected\s+)?constructor\s*\(", m_line):
                    key = "ctor:constructor"
                else:
                    m_ts = re.match(
                        r"^(?:public\s+|private\s+|protected\s+|static\s+|readonly\s+|async\s+|abstract\s+|override\s+|get\s+|set\s+)*"
                        r"([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:\??\s*[:=<\(])",
                        m_line,
                    )
                    if m_ts:
                        key = f"mem:{m_ts.group(1)}"
            elif lang == "go":
                m_go = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\b", m_line)
                if m_go:
                    key = f"mem:{m_go.group(1)}"

            if key:
                segs.append(_SemanticSegment("decl", key, member_text))
            else:
                other_idx += 1
                segs.append(_SemanticSegment("other", f"other:{other_idx}", member_text))

    return header, open_d, close_d, segs, indent, mode, trailing_comma


def _merge_member_segments_3way(
    b_segs: list[_SemanticSegment],
    o_segs: list[_SemanticSegment],
    t_segs: list[_SemanticSegment],
    *,
    label: str,
) -> tuple[bool, list[_SemanticSegment] | None, str | None]:
    def _to_map(segs: list[_SemanticSegment]) -> tuple[dict[str, _SemanticSegment], list[str]] | None:
        m: dict[str, _SemanticSegment] = {}
        order: list[str] = []
        for s in segs:
            if s.key in m:
                return None
            m[s.key] = s
            order.append(s.key)
        return m, order

    bm_t = _to_map(b_segs)
    om_t = _to_map(o_segs)
    tm_t = _to_map(t_segs)
    if bm_t is None or om_t is None or tm_t is None:
        return False, None, f"Duplicate member keys inside '{label}'"
    b_map, b_ord = bm_t
    o_map, o_ord = om_t
    t_map, t_ord = tm_t

    ordered_keys: list[str] = []
    for k in (*b_ord, *o_ord, *t_ord):
        if k not in ordered_keys:
            ordered_keys.append(k)

    merged: list[_SemanticSegment] = []
    for k in ordered_keys:
        bs = b_map.get(k)
        os_ = o_map.get(k)
        ts = t_map.get(k)
        bv = _norm_body(bs.text) if bs else None
        ov = _norm_body(os_.text) if os_ else None
        tv = _norm_body(ts.text) if ts else None
        if ov == tv:
            chosen = os_
        elif ov == bv:
            chosen = ts
        elif tv == bv:
            chosen = os_
        else:
            return False, None, f"Overlapping conflicting edits to member '{k}' inside '{label}'"
        if chosen is not None:
            merged.append(chosen)
    return True, merged, None


def _try_recursive_container_merge(
    rel_path: str,
    key: str,
    bv: str | None,
    ov: str | None,
    tv: str | None,
) -> tuple[bool, str | None, str | None]:
    """Attempt recursive member-level 3-way merge inside a container declaration."""
    if bv is None or ov is None or tv is None:
        return False, None, f"Delete/modify conflict on container '{key}' in '{rel_path}'"
    lang = _detect_lang(rel_path)

    if lang == "python" and key.startswith("cls:"):
        b_sp = _split_py_class(bv)
        o_sp = _split_py_class(ov)
        t_sp = _split_py_class(tv)
        if b_sp is None or o_sp is None or t_sp is None:
            return False, None, f"Unable to parse class '{key}' in '{rel_path}'"
        b_hdr, b_segs, _ = b_sp
        o_hdr, o_segs, o_indent = o_sp
        t_hdr, t_segs, _ = t_sp
        if o_hdr == t_hdr:
            merged_hdr = o_hdr
        elif o_hdr == b_hdr:
            merged_hdr = t_hdr
        elif t_hdr == b_hdr:
            merged_hdr = o_hdr
        else:
            return False, None, f"Conflicting header edits on class '{key}' in '{rel_path}'"
        ok, merged_segs, err = _merge_member_segments_3way(
            b_segs, o_segs, t_segs, label=f"{rel_path}:{key}"
        )
        if not ok or merged_segs is None:
            return False, None, err
        if not merged_segs:
            result = f"{merged_hdr}\n{o_indent}pass"
        else:
            parts: list[str] = []
            for idx, seg in enumerate(merged_segs):
                if idx > 0:
                    prev = merged_segs[idx - 1]
                    if seg.kind == "decl" and seg.key.startswith("fn:") or (
                        prev.kind == "decl" and prev.key.startswith("fn:")
                    ) or prev.key == "__docstring__":
                        parts.append("")
                parts.append(seg.text)
            result = merged_hdr + "\n" + "\n".join(parts)
        try:
            ast.parse(result)
        except SyntaxError as exc:
            return False, None, f"Merged class '{key}' failed Python parse: {exc.msg}"
        return True, result, None

    if lang in ("typescript", "rust", "go"):
        b_sp = _split_brace_container(bv, lang=lang)
        o_sp = _split_brace_container(ov, lang=lang)
        t_sp = _split_brace_container(tv, lang=lang)
        if b_sp is None or o_sp is None or t_sp is None:
            return False, None, f"Overlapping conflicting edits to symbol '{key}' in '{rel_path}'"
        b_hdr, open_d, close_d, b_segs, _, mode, b_tc = b_sp
        o_hdr, o_open, o_close, o_segs, o_indent, o_mode, o_tc = o_sp
        t_hdr, t_open, t_close, t_segs, _, t_mode, t_tc = t_sp
        if (open_d, close_d, mode) != (o_open, o_close, o_mode) or (open_d, close_d, mode) != (t_open, t_close, t_mode):
            return False, None, f"Incompatible container kinds for '{key}' in '{rel_path}'"
        if o_hdr == t_hdr:
            merged_hdr = o_hdr
        elif o_hdr == b_hdr:
            merged_hdr = t_hdr
        elif t_hdr == b_hdr:
            merged_hdr = o_hdr
        else:
            return False, None, f"Conflicting header edits on container '{key}' in '{rel_path}'"
        ok, merged_segs, err = _merge_member_segments_3way(
            b_segs, o_segs, t_segs, label=f"{rel_path}:{key}"
        )
        if not ok or merged_segs is None:
            return False, None, err
        if not merged_segs:
            result = f"{merged_hdr} {open_d}{close_d}"
        elif mode == "comma":
            use_tc = o_tc or t_tc or b_tc
            rendered: list[str] = []
            for idx, seg in enumerate(merged_segs):
                lines_seg = seg.text.splitlines()
                indented = "\n".join(
                    (o_indent + ln.lstrip("\t ") if not ln.startswith(o_indent) else ln)
                    if ln.strip()
                    else ln
                    for ln in lines_seg
                )
                suffix = "," if (idx < len(merged_segs) - 1 or use_tc) else ""
                rendered.append(indented + suffix)
            result = f"{merged_hdr} {open_d}\n" + "\n".join(rendered) + f"\n{close_d}"
        else:
            rendered = []
            for idx, seg in enumerate(merged_segs):
                if idx > 0 and ("\n" in seg.text or "\n" in merged_segs[idx - 1].text):
                    rendered.append("")
                rendered.append(seg.text)
            result = f"{merged_hdr} {open_d}\n" + "\n".join(rendered) + f"\n{close_d}"
        if _scan_balanced_delimiters(rel_path, result, lang=lang):
            return False, None, f"Merged container '{key}' failed balanced delimiter check in '{rel_path}'"
        return True, result, None

    return False, None, f"Overlapping conflicting edits to symbol '{key}' in '{rel_path}'"


def _extract_container_member_map(rel_path: str, key: str, text: str) -> dict[str, str] | None:
    """Extract normalized ``{member_key: member_body}`` inside a container decl."""
    lang = _detect_lang(rel_path)
    if lang == "python" and key.startswith("cls:"):
        sp = _split_py_class(text)
        if sp is None:
            return None
        return {s.key: _norm_body(s.text) for s in sp[1] if s.kind == "decl"}
    if lang in ("typescript", "rust", "go"):
        sp = _split_brace_container(text, lang=lang)
        if sp is None:
            return None
        return {s.key: _norm_body(s.text) for s in sp[3] if s.kind == "decl"}
    return None


def _extract_symbol_names_for_removal(rel_path: str, source: str) -> set[str]:
    """Extract top-level and container member symbol names for 3-way deleted-callee detection."""
    lang = _detect_lang(rel_path)
    names: set[str] = set()
    segs = _segment_source(rel_path, source)
    if segs is None:
        return names
    for seg in segs:
        if seg.kind != "decl":
            continue
        if ":" in seg.key:
            sym = seg.key.split(":", 1)[1]
            # Go receiver method `meth:Type.Method`
            if lang == "go" and "." in sym:
                sym = sym.split(".", 1)[1]
            if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", sym):
                names.add(sym)
        mmap = _extract_container_member_map(rel_path, seg.key, seg.text)
        if mmap:
            for mk in mmap:
                msym = mk.split(":", 1)[1] if ":" in mk else mk
                if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", msym):
                    names.add(msym)
    return names


_COMMON_METHOD_SKIP: frozenset[str] = frozenset({
    "get", "set", "keys", "values", "items", "pop", "append", "update",
    "strip", "split", "join", "format", "read", "write", "close", "open",
    "len", "str", "int", "float", "bool", "list", "dict", "map", "filter",
    "reduce", "push", "shift", "slice", "find", "match", "replace",
    "toString", "valueOf", "clone", "default", "new", "from", "into",
})


def _check_removed_symbols(
    repo_root: Path,
    changed_files: Sequence[str],
    cone_files: Sequence[str],
    base_snapshots: Mapping[str, str] | None,
) -> list[SemanticViolation]:
    """3-way removed-symbol check: flag any symbol removed since ``base`` still called in ``Cone_1``."""
    if not base_snapshots:
        return []
    violations: list[SemanticViolation] = []
    # Collect removed symbols across changed files
    removed: dict[str, set[str]] = {}  # removed_sym -> set of origin files that removed it
    for rel in changed_files:
        if rel not in base_snapshots:
            continue
        full = repo_root / rel
        if not full.is_file():
            continue
        base_src = base_snapshots[rel]
        merged_src = full.read_text(encoding="utf-8", errors="replace")
        base_syms = _extract_symbol_names_for_removal(rel, base_src)
        merged_syms = _extract_symbol_names_for_removal(rel, merged_src)
        for sym in sorted(base_syms - merged_syms):
            if sym in ("__init__", "init", "constructor", "main", "new"):
                continue
            removed.setdefault(sym, set()).add(rel)

    if not removed:
        return []

    for cfile in cone_files:
        full = repo_root / cfile
        if not full.is_file():
            continue
        lang = _detect_lang(cfile)
        if lang is None:
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        file_syms = _extract_symbol_names_for_removal(cfile, src)

        if lang == "python":
            try:
                tree = ast.parse(src, filename=cfile)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Name) and node.func.id in removed:
                    sym = node.func.id
                    if sym in file_syms and cfile not in removed[sym]:
                        continue
                    origins = ", ".join(sorted(removed[sym]))
                    violations.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=cfile,
                            symbol=sym,
                            message=(
                                f"Removed/renamed symbol '{sym}' (deleted from {origins}) "
                                f"is still called at line {node.lineno}"
                            ),
                            line=node.lineno,
                        )
                    )
                elif isinstance(node.func, ast.Attribute) and node.func.attr in removed:
                    sym = node.func.attr
                    is_self = isinstance(node.func.value, ast.Name) and node.func.value.id == "self"
                    if not is_self and sym in _COMMON_METHOD_SKIP:
                        continue
                    if is_self and sym in file_syms:
                        continue
                    origins = ", ".join(sorted(removed[sym]))
                    if is_self or cfile in removed[sym] or not (sym in file_syms):
                        if is_self or (isinstance(node.func.value, ast.Name) and sym not in file_syms):
                            violations.append(
                                SemanticViolation(
                                    stage="deleted_callee",
                                    severity="ERROR",
                                    file_path=cfile,
                                    symbol=sym,
                                    message=(
                                        f"Removed/renamed symbol '{sym}' (deleted from {origins}) "
                                        f"is still called at line {node.lineno}"
                                    ),
                                    line=node.lineno,
                                )
                            )
        else:
            stripped_src = _strip_comments_and_strings(src, lang=lang)
            for sym, origin_set in sorted(removed.items()):
                if sym in file_syms and cfile not in origin_set:
                    continue
                # Match bare `sym(`, qualified `mod.sym(` / `mod::sym(` (avoiding decl lines)
                pat = re.compile(rf"(?<!fn\s)(?<!func\s)(?<!function\s)\b{re.escape(sym)}\s*\(")
                for m in pat.finditer(stripped_src):
                    # Skip common method name when called via `.sym(` on an unrelated object
                    if sym in _COMMON_METHOD_SKIP and m.start() > 0 and stripped_src[m.start() - 1] == ".":
                        continue
                    lineno = stripped_src[: m.start()].count("\n") + 1
                    origins = ", ".join(sorted(origin_set))
                    violations.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=cfile,
                            symbol=sym,
                            message=(
                                f"Removed/renamed symbol '{sym}' (deleted from {origins}) "
                                f"is still called at line {lineno}"
                            ),
                            line=lineno,
                        )
                    )
    return violations


def _check_semantic_clobber(
    repo_root: Path,
    changed_files: Sequence[str],
    base_snapshots: Mapping[str, str] | None,
    ours_snapshots: Mapping[str, str] | None,
    theirs_snapshots: Mapping[str, str] | None,
) -> list[SemanticViolation]:
    if not (base_snapshots and ours_snapshots and theirs_snapshots):
        return []
    violations: list[SemanticViolation] = []
    for rel in changed_files:
        if rel not in base_snapshots or rel not in ours_snapshots or rel not in theirs_snapshots:
            continue
        full = repo_root / rel
        if not full.is_file():
            continue
        merged_src = full.read_text(encoding="utf-8", errors="replace")
        base_map = _extract_decl_map(rel, base_snapshots[rel])
        ours_map = _extract_decl_map(rel, ours_snapshots[rel])
        theirs_map = _extract_decl_map(rel, theirs_snapshots[rel])
        merged_map = _extract_decl_map(rel, merged_src)
        if base_map is None or ours_map is None or theirs_map is None or merged_map is None:
            continue

        all_keys = set(base_map) | set(ours_map) | set(theirs_map)
        ours_changed = {k for k in all_keys if ours_map.get(k) != base_map.get(k)}
        theirs_changed = {k for k in all_keys if theirs_map.get(k) != base_map.get(k)}

        # Disjoint edits from ours must survive
        for k in sorted(ours_changed - theirs_changed):
            expected = ours_map.get(k)
            actual = merged_map.get(k)
            if actual != expected:
                violations.append(
                    SemanticViolation(
                        stage="semantic_clobber",
                        severity="ERROR",
                        file_path=rel,
                        symbol=k,
                        message=(
                            f"Silent semantic clobber detected: 'ours' branch change to '{k}' "
                            f"was dropped or altered in merged output"
                        ),
                    )
                )

        # Disjoint edits from theirs must survive
        for k in sorted(theirs_changed - ours_changed):
            expected = theirs_map.get(k)
            actual = merged_map.get(k)
            if actual != expected:
                violations.append(
                    SemanticViolation(
                        stage="semantic_clobber",
                        severity="ERROR",
                        file_path=rel,
                        symbol=k,
                        message=(
                            f"Silent semantic clobber detected: 'theirs' branch change to '{k}' "
                            f"was dropped or altered in merged output"
                        ),
                    )
                )

        # Member-level check for containers modified on both branches
        for k in sorted(ours_changed & theirs_changed):
            b_txt = base_map.get(k)
            o_txt = ours_map.get(k)
            t_txt = theirs_map.get(k)
            m_txt = merged_map.get(k)
            if not (b_txt and o_txt and t_txt and m_txt):
                continue
            b_mem = _extract_container_member_map(rel, k, b_txt)
            o_mem = _extract_container_member_map(rel, k, o_txt)
            t_mem = _extract_container_member_map(rel, k, t_txt)
            m_mem = _extract_container_member_map(rel, k, m_txt)
            if b_mem is None or o_mem is None or t_mem is None or m_mem is None:
                continue
            mkeys = set(b_mem) | set(o_mem) | set(t_mem)
            o_mchg = {mk for mk in mkeys if o_mem.get(mk) != b_mem.get(mk)}
            t_mchg = {mk for mk in mkeys if t_mem.get(mk) != b_mem.get(mk)}
            for mk in sorted(o_mchg - t_mchg):
                if m_mem.get(mk) != o_mem.get(mk):
                    violations.append(
                        SemanticViolation(
                            stage="semantic_clobber",
                            severity="ERROR",
                            file_path=rel,
                            symbol=f"{k}.{mk}",
                            message=(
                                f"Silent semantic clobber detected: 'ours' branch change to "
                                f"member '{mk}' in '{k}' was dropped or altered"
                            ),
                        )
                    )
            for mk in sorted(t_mchg - o_mchg):
                if m_mem.get(mk) != t_mem.get(mk):
                    violations.append(
                        SemanticViolation(
                            stage="semantic_clobber",
                            severity="ERROR",
                            file_path=rel,
                            symbol=f"{k}.{mk}",
                            message=(
                                f"Silent semantic clobber detected: 'theirs' branch change to "
                                f"member '{mk}' in '{k}' was dropped or altered"
                            ),
                        )
                    )

    return violations


# ---------------------------------------------------------------------------
# Grouped Import 3-Way Set Merge (Python, TS/JS, Rust, Go)
# ---------------------------------------------------------------------------


def _set_merge_ordered(
    b_items: list[str], o_items: list[str], t_items: list[str]
) -> list[str]:
    b_set = set(b_items)
    o_set = set(o_items)
    t_set = set(t_items)
    rem_o = b_set - o_set
    rem_t = b_set - t_set
    out: list[str] = []
    seen: set[str] = set()
    for item in (*o_items, *t_items):
        if item in seen:
            continue
        if item in rem_o or item in rem_t:
            continue
        seen.add(item)
        out.append(item)
    return out


def _merge_imports_3way(
    lang: str | None,
    b_imp: list[_SemanticSegment],
    o_imp: list[_SemanticSegment],
    t_imp: list[_SemanticSegment],
) -> list[str]:
    """Perform grouped 3-way set merge of imports for Python, TS/JS, Rust, or Go."""
    if lang == "python":
        def _parse_py_imps(segs: list[_SemanticSegment]) -> tuple[dict[tuple[int, str], list[str]], list[str]]:
            groups: dict[tuple[int, str], list[str]] = {}
            plain: list[str] = []
            for s in segs:
                try:
                    tree = ast.parse(s.text)
                except SyntaxError:
                    plain.append(s.text.strip())
                    continue
                if len(tree.body) == 1 and isinstance(tree.body[0], ast.ImportFrom):
                    node = tree.body[0]
                    if any(a.name == "*" for a in node.names):
                        plain.append(s.text.strip())
                        continue
                    gkey = (node.level or 0, node.module or "")
                    items = groups.setdefault(gkey, [])
                    for a in node.names:
                        spec = f"{a.name} as {a.asname}" if a.asname else a.name
                        if spec not in items:
                            items.append(spec)
                else:
                    plain.append(s.text.strip())
            return groups, plain

        bg, bp = _parse_py_imps(b_imp)
        og, op = _parse_py_imps(o_imp)
        tg, tp = _parse_py_imps(t_imp)
        merged_plain = _set_merge_ordered(bp, op, tp)
        all_gkeys: list[tuple[int, str]] = []
        for k in (*og.keys(), *tg.keys(), *bg.keys()):
            if k not in all_gkeys:
                all_gkeys.append(k)
        future_lines: list[str] = []
        from_lines: list[str] = []
        for gkey in all_gkeys:
            level, mod = gkey
            items = _set_merge_ordered(bg.get(gkey, []), og.get(gkey, []), tg.get(gkey, []))
            if not items:
                continue
            prefix = "." * level + mod
            line = f"from {prefix} import {', '.join(items)}"
            if mod == "__future__" and level == 0:
                future_lines.append(line)
            else:
                from_lines.append(line)
        return future_lines + merged_plain + from_lines

    if lang == "typescript":
        ts_named_re = re.compile(
            r"""^\s*import\s+(type\s+)?\{\s*([\s\S]*?)\s*\}\s+from\s+(['"])([^'"]+)\3\s*;?\s*$"""
        )

        def _parse_ts_imps(segs: list[_SemanticSegment]) -> tuple[dict[tuple[bool, str], tuple[str, list[str]]], list[str]]:
            groups: dict[tuple[bool, str], tuple[str, list[str]]] = {}
            plain: list[str] = []
            for s in segs:
                m = ts_named_re.match(s.text.strip())
                if not m:
                    plain.append(s.text)
                    continue
                is_type = bool(m.group(1))
                quote = m.group(3)
                spec = m.group(4)
                raw_items = [re.sub(r"\s+", " ", p.strip()) for p in m.group(2).split(",") if p.strip()]
                gkey = (is_type, spec)
                if gkey not in groups:
                    groups[gkey] = (quote, [])
                cur_list = groups[gkey][1]
                for it in raw_items:
                    if it not in cur_list:
                        cur_list.append(it)
            return groups, plain

        bg, bp = _parse_ts_imps(b_imp)
        og, op = _parse_ts_imps(o_imp)
        tg, tp = _parse_ts_imps(t_imp)
        merged_plain = _set_merge_ordered(bp, op, tp)
        all_gkeys: list[tuple[bool, str]] = []
        for k in (*og.keys(), *tg.keys(), *bg.keys()):
            if k not in all_gkeys:
                all_gkeys.append(k)
        named_lines: list[str] = []
        for gkey in all_gkeys:
            is_type, spec = gkey
            items = _set_merge_ordered(
                bg.get(gkey, ("'", []))[1],
                og.get(gkey, ("'", []))[1],
                tg.get(gkey, ("'", []))[1],
            )
            if not items:
                continue
            quote = (og.get(gkey) or tg.get(gkey) or bg.get(gkey) or ("'", []))[0]
            kw = "import type" if is_type else "import"
            named_lines.append(f"{kw} {{ {', '.join(items)} }} from {quote}{spec}{quote};")
        return merged_plain + named_lines

    if lang == "rust":
        rs_use_parse_re = re.compile(
            r"^\s*((?:pub(?:\([^)]*\))?\s+)?)use\s+([\s\S]+?);\s*$"
        )

        def _parse_rs_imps(segs: list[_SemanticSegment]) -> tuple[dict[tuple[str, str], list[str]], list[str]]:
            groups: dict[tuple[str, str], list[str]] = {}
            plain: list[str] = []
            for s in segs:
                m = rs_use_parse_re.match(s.text.strip())
                if not m:
                    plain.append(s.text)
                    continue
                vis = m.group(1)
                expr = re.sub(r"\s+", " ", m.group(2).strip())
                if "{" in expr:
                    if not expr.endswith("}") or expr.count("{") > 1:
                        plain.append(s.text)
                        continue
                    prefix_part, brace_part = expr.split("{", 1)
                    prefix = prefix_part.rstrip(": ").strip()
                    inner = brace_part[:-1]
                    if not prefix:
                        plain.append(s.text)
                        continue
                    items = [re.sub(r"\s+", " ", p.strip()) for p in inner.split(",") if p.strip()]
                    gkey = (vis, prefix)
                    cur = groups.setdefault(gkey, [])
                    for it in items:
                        if it not in cur:
                            cur.append(it)
                elif "::" in expr:
                    prefix, item = expr.rsplit("::", 1)
                    prefix = prefix.strip()
                    item = item.strip()
                    if not prefix or not item:
                        plain.append(s.text)
                        continue
                    gkey = (vis, prefix)
                    cur = groups.setdefault(gkey, [])
                    if item not in cur:
                        cur.append(item)
                else:
                    plain.append(s.text)
            return groups, plain

        bg, bp = _parse_rs_imps(b_imp)
        og, op = _parse_rs_imps(o_imp)
        tg, tp = _parse_rs_imps(t_imp)
        merged_plain = _set_merge_ordered(bp, op, tp)
        all_gkeys: list[tuple[str, str]] = []
        for k in (*og.keys(), *tg.keys(), *bg.keys()):
            if k not in all_gkeys:
                all_gkeys.append(k)
        grouped_lines: list[str] = []
        for gkey in all_gkeys:
            vis, prefix = gkey
            items = _set_merge_ordered(bg.get(gkey, []), og.get(gkey, []), tg.get(gkey, []))
            if not items:
                continue
            if len(items) == 1:
                grouped_lines.append(f"{vis}use {prefix}::{items[0]};")
            else:
                grouped_lines.append(f"{vis}use {prefix}::{{{', '.join(items)}}};")
        return grouped_lines + merged_plain

    if lang == "go":
        def _parse_go_imps(segs: list[_SemanticSegment]) -> tuple[list[str], bool]:
            specs: list[str] = []
            used_block = False
            for s in segs:
                if "import (" in s.text or "import(" in s.text:
                    used_block = True
                for alias, path in _extract_go_imports_from_source(s.text):
                    spec = f'{alias} "{path}"' if alias else f'"{path}"'
                    if spec not in specs:
                        specs.append(spec)
            return specs, used_block

        bs, b_blk = _parse_go_imps(b_imp)
        os_, o_blk = _parse_go_imps(o_imp)
        ts, t_blk = _parse_go_imps(t_imp)
        merged_specs = _set_merge_ordered(bs, os_, ts)
        if not merged_specs:
            return []
        if len(merged_specs) == 1 and not (b_blk or o_blk or t_blk):
            return [f"import {merged_specs[0]}"]
        body = "\n".join(f"\t{sp}" for sp in merged_specs)
        return [f"import (\n{body}\n)"]

    # Default fallback: whole-statement 3-way set merge
    return _set_merge_ordered(
        [s.text for s in b_imp],
        [s.text for s in o_imp],
        [s.text for s in t_imp],
    )


# ---------------------------------------------------------------------------
# Built-in Pure-Python Semistructured 3-Way AST Merge Engine
# ---------------------------------------------------------------------------


def _builtin_ast_3way_merge(
    rel_path: str,
    base_text: str,
    ours_text: str,
    theirs_text: str,
) -> tuple[bool, str | None, str | None]:
    """Return ``(ok, merged_text, conflict_reason)`` for a single file."""
    if ours_text == theirs_text:
        return True, ours_text, None
    if ours_text == base_text:
        return True, theirs_text, None
    if theirs_text == base_text:
        return True, ours_text, None

    base_segs = _segment_source(rel_path, base_text)
    ours_segs = _segment_source(rel_path, ours_text)
    theirs_segs = _segment_source(rel_path, theirs_text)
    if base_segs is None or ours_segs is None or theirs_segs is None:
        return False, None, f"Unable to structurally segment '{rel_path}' for 3-way AST merge"

    def _split_groups(
        segs: list[_SemanticSegment],
    ) -> tuple[list[_SemanticSegment], list[_SemanticSegment], dict[str, str], list[str]]:
        headers = [s for s in segs if s.kind == "header"]
        imports = [s for s in segs if s.kind == "import"]
        body_map: dict[str, str] = {}
        body_order: list[str] = []
        for s in segs:
            if s.kind in ("decl", "other"):
                if s.key in body_map:
                    return headers, imports, {}, []  # duplicate symbol key -> fail closed
                body_map[s.key] = s.text
                body_order.append(s.key)
        return headers, imports, body_map, body_order

    b_hdr, b_imp, b_map, b_ord = _split_groups(base_segs)
    o_hdr, o_imp, o_map, o_ord = _split_groups(ours_segs)
    t_hdr, t_imp, t_map, t_ord = _split_groups(theirs_segs)

    # Check if any side had duplicate keys (indicated by empty map when decls existed)
    for segs, m in ((base_segs, b_map), (ours_segs, o_map), (theirs_segs, t_map)):
        if any(s.kind in ("decl", "other") for s in segs) and not m:
            return False, None, f"Duplicate declaration keys detected in '{rel_path}'"

    # 1. Merge headers
    b_h = "\n".join(s.text for s in b_hdr)
    o_h = "\n".join(s.text for s in o_hdr)
    t_h = "\n".join(s.text for s in t_hdr)
    if o_h == t_h:
        merged_header = o_h
    elif o_h == b_h:
        merged_header = t_h
    elif t_h == b_h:
        merged_header = o_h
    else:
        return False, None, f"Conflicting header edits in '{rel_path}'"

    # 2. Merge imports (grouped 3-way set merge per language)
    lang = _detect_lang(rel_path)
    merged_imports = _merge_imports_3way(lang, b_imp, o_imp, t_imp)

    # 3. Merge declarations & other top-level units (with recursive container member merge)
    ordered_keys: list[str] = []
    for k in (*b_ord, *o_ord, *t_ord):
        if k not in ordered_keys:
            ordered_keys.append(k)

    merged_decls: list[str] = []
    for k in ordered_keys:
        bv = b_map.get(k)
        ov = o_map.get(k)
        tv = t_map.get(k)
        if ov == tv:
            chosen = ov
        elif ov == bv:
            chosen = tv
        elif tv == bv:
            chosen = ov
        else:
            rec_ok, rec_text, rec_err = _try_recursive_container_merge(
                rel_path, k, bv, ov, tv
            )
            if not rec_ok or rec_text is None:
                return (
                    False,
                    None,
                    rec_err or f"Overlapping conflicting edits to symbol '{k}' in '{rel_path}'",
                )
            chosen = rec_text
        if chosen is not None:
            merged_decls.append(chosen)

    parts: list[str] = []
    if merged_header.strip():
        parts.append(merged_header.rstrip("\n"))
    if merged_imports:
        parts.append("\n".join(merged_imports))
    if merged_decls:
        sep = "\n\n\n" if lang == "python" else "\n\n"
        parts.append(sep.join(merged_decls))

    merged_text = "\n\n".join(parts).rstrip("\n") + "\n"
    return True, merged_text, None


# ---------------------------------------------------------------------------
# Stage 2: Scoped lint/type check
# ---------------------------------------------------------------------------


def _run_scoped_lint_type(
    repo_root: Path,
    cone_files: Sequence[str],
    *,
    command_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> tuple[dict[str, Any], list[SemanticViolation]]:
    violations: list[SemanticViolation] = []
    checks_run: list[str] = []

    py_files = [f for f in cone_files if f.endswith(".py") and (repo_root / f).is_file()]
    if py_files:
        ruff_bin = shutil.which("ruff")
        ruff_cmd: list[str] | None = None
        if command_runner is not None:
            ruff_cmd = ["ruff", "check", "--select", "E,F", *py_files]
        elif ruff_bin:
            ruff_cmd = [ruff_bin, "check", "--select", "E,F", *py_files]
        else:
            try:
                import importlib.util

                if importlib.util.find_spec("ruff") is not None:
                    ruff_cmd = [sys.executable, "-m", "ruff", "check", "--select", "E,F", *py_files]
            except Exception:
                ruff_cmd = None
        if ruff_cmd is not None:
            checks_run.append("ruff")
            rc, out, err = _run_cmd(
                ruff_cmd, repo_root, timeout_s=timeout_s, command_runner=command_runner
            )
            if rc != 0:
                detail = (out or err or f"ruff exited {rc}").strip()
                violations.append(
                    SemanticViolation(
                        stage="scoped_lint_type",
                        severity="ERROR",
                        file_path=py_files[0],
                        symbol=None,
                        message=f"Scoped ruff check failed (rc={rc}): {detail[:500]}",
                    )
                )

    ts_files = [
        f for f in cone_files if _detect_lang(f) == "typescript" and (repo_root / f).is_file()
    ]
    if ts_files and (repo_root / "tsconfig.json").is_file():
        tsc_bin = shutil.which("tsc")
        if command_runner is not None or tsc_bin:
            checks_run.append("tsc")
            rc, out, err = _run_cmd(
                [tsc_bin or "tsc", "--noEmit"],
                repo_root,
                timeout_s=timeout_s,
                command_runner=command_runner,
            )
            if rc != 0:
                detail = (out or err or f"tsc exited {rc}").strip()
                violations.append(
                    SemanticViolation(
                        stage="scoped_lint_type",
                        severity="ERROR",
                        file_path=ts_files[0],
                        symbol=None,
                        message=f"Scoped tsc --noEmit failed (rc={rc}): {detail[:500]}",
                    )
                )

    rs_files = [f for f in cone_files if f.endswith(".rs") and (repo_root / f).is_file()]
    if rs_files and (repo_root / "Cargo.toml").is_file():
        cargo_bin = shutil.which("cargo")
        if command_runner is not None or cargo_bin:
            checks_run.append("cargo")
            rc, out, err = _run_cmd(
                [cargo_bin or "cargo", "check"],
                repo_root,
                timeout_s=timeout_s,
                command_runner=command_runner,
            )
            if rc != 0:
                detail = (out or err or f"cargo check exited {rc}").strip()
                violations.append(
                    SemanticViolation(
                        stage="scoped_lint_type",
                        severity="ERROR",
                        file_path=rs_files[0],
                        symbol=None,
                        message=f"Scoped cargo check failed (rc={rc}): {detail[:500]}",
                    )
                )

    go_files = [f for f in cone_files if f.endswith(".go") and (repo_root / f).is_file()]
    if go_files and (repo_root / "go.mod").is_file():
        go_bin = shutil.which("go")
        if command_runner is not None or go_bin:
            checks_run.append("go_vet")
            rc, out, err = _run_cmd(
                [go_bin or "go", "vet", "./..."],
                repo_root,
                timeout_s=timeout_s,
                command_runner=command_runner,
            )
            if rc != 0:
                detail = (out or err or f"go vet exited {rc}").strip()
                violations.append(
                    SemanticViolation(
                        stage="scoped_lint_type",
                        severity="ERROR",
                        file_path=go_files[0],
                        symbol=None,
                        message=f"Scoped go vet failed (rc={rc}): {detail[:500]}",
                    )
                )

    return {"ok": len(violations) == 0, "checks_run": checks_run, "violations": len(violations)}, violations


# ---------------------------------------------------------------------------
# Stage 3: incremental_ci cone tests + ALWAYS_ON_INVARIANT_TESTS
# ---------------------------------------------------------------------------


def _select_cone_tests(
    repo_root: Path,
    changed_files: Sequence[str],
    cone_files: Sequence[str],
    *,
    include_always_on_invariants: bool = True,
) -> list[str]:
    from fractalpus.incremental_ci import ALWAYS_ON_INVARIANT_TESTS, select_affected_tests

    selected: set[str] = set()
    try:
        receipt = select_affected_tests(
            repo_root,
            list(changed_files),
            use_cache=False,
        )
        for t in receipt.get("selected_tests") or []:
            norm = _norm_rel(str(t))
            if (repo_root / norm).is_file():
                selected.add(norm)
    except Exception:
        pass

    if include_always_on_invariants:
        for inv in ALWAYS_ON_INVARIANT_TESTS:
            norm = _norm_rel(inv)
            if (repo_root / norm).is_file():
                selected.add(norm)

    # Include any test files discovered directly in Cone_1(delta)
    for f in cone_files:
        base = posixpath.basename(f)
        if f.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py")):
            if (repo_root / f).is_file():
                selected.add(f)

    return sorted(selected)


# ---------------------------------------------------------------------------
# Main Phase-4 Gate Entrypoint
# ---------------------------------------------------------------------------


def run_phase4_semantic_gate(
    repo_root: str | Path,
    changed_files: Sequence[str],
    *,
    base_snapshots: Mapping[str, str] | None = None,
    ours_snapshots: Mapping[str, str] | None = None,
    theirs_snapshots: Mapping[str, str] | None = None,
    run_lint_type: bool = True,
    run_cone_tests: bool = True,
    include_always_on_invariants: bool = True,
    command_runner: Callable[..., Any] | None = None,
    pytest_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> Phase4GateResult:
    """Execute the 3-stage fail-closed Phase-4 Semantic Verification Gate."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    norm_changed = tuple(sorted({_norm_rel(f) for f in changed_files if _norm_rel(f)}))
    stages: dict[str, dict[str, Any]] = {}
    violations: list[SemanticViolation] = []
    cone_files: tuple[str, ...] = norm_changed
    selected_tests: tuple[str, ...] = ()

    try:
        # Compute Cone_1(delta)
        cone_list, _forward = discover_cone_1(root, norm_changed)
        cone_files = tuple(cone_list)
        all_files = _walk_repo_source_files(root)
        all_file_set = set(all_files) | set(cone_files)
        py_index = _build_py_module_index(all_file_set)

        # Stage 1 + Stage 2 import checks per language
        py_cone = [f for f in cone_files if _detect_lang(f) == "python"]
        ts_cone = [f for f in cone_files if _detect_lang(f) == "typescript"]
        rs_cone = [f for f in cone_files if _detect_lang(f) == "rust"]
        go_cone = [f for f in cone_files if _detect_lang(f) == "go"]

        s1_viols: list[SemanticViolation] = []
        s2_import_viols: list[SemanticViolation] = []

        # Conflict marker check for any non-code changed files too
        for f in cone_files:
            if _detect_lang(f) is None and (root / f).is_file():
                try:
                    src = (root / f).read_text(encoding="utf-8", errors="replace")
                    s1_viols.extend(_check_conflict_markers(f, src))
                except OSError:
                    pass

        if py_cone:
            v1, v2 = _verify_python_cone(root, py_cone, all_file_set, py_index)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        if ts_cone:
            v1, v2 = _verify_ts_cone(root, ts_cone, all_file_set)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        if rs_cone:
            v1, v2 = _verify_rust_cone(root, rs_cone, all_file_set)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        if go_cone:
            v1, v2 = _verify_go_cone(root, go_cone, all_file_set)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)

        clobber_viols = _check_semantic_clobber(
            root, norm_changed, base_snapshots, ours_snapshots, theirs_snapshots
        )
        s1_viols.extend(clobber_viols)

        removed_viols = _check_removed_symbols(
            root, norm_changed, cone_files, base_snapshots
        )
        s1_viols.extend(removed_viols)

        violations.extend(s1_viols)
        stages["stage1_ast_and_contracts"] = {
            "ok": len(s1_viols) == 0,
            "checked_files": len(cone_files),
            "violations": len(s1_viols),
        }

        # Stage 2: Cross-file imports + scoped lint/type
        s2_viols: list[SemanticViolation] = list(s2_import_viols)
        lint_info: dict[str, Any] = {"ok": True, "checks_run": [], "violations": 0}
        if run_lint_type and not s1_viols:
            lint_info, lint_viols = _run_scoped_lint_type(
                root,
                cone_files,
                command_runner=command_runner,
                timeout_s=timeout_s,
            )
            s2_viols.extend(lint_viols)

        violations.extend(s2_viols)
        stages["stage2_cone_imports_and_lint"] = {
            "ok": len(s2_viols) == 0,
            "cone_size": len(cone_files),
            "checks_run": lint_info["checks_run"],
            "violations": len(s2_viols),
        }

        # Stage 3: incremental_ci cone tests + ALWAYS_ON_INVARIANT_TESTS
        selected_list = _select_cone_tests(
            root,
            norm_changed,
            cone_files,
            include_always_on_invariants=include_always_on_invariants,
        )
        selected_tests = tuple(selected_list)
        s3_viols: list[SemanticViolation] = []
        s3_ran = False
        if run_cone_tests and selected_list and not violations:
            s3_ran = True
            if pytest_runner is not None:
                res = pytest_runner(selected_list, root)
                if isinstance(res, bool):
                    rc, detail = (0, "") if res else (1, "pytest_runner returned False")
                elif hasattr(res, "returncode"):
                    rc = int(res.returncode)
                    detail = (
                        str(getattr(res, "stderr", "") or "")
                        or str(getattr(res, "stdout", "") or "")
                    ).strip()
                elif isinstance(res, tuple) and len(res) >= 1:
                    rc = int(res[0])
                    detail = str(res[2] if len(res) > 2 and res[2] else (res[1] if len(res) > 1 else "")).strip()
                else:
                    rc, detail = 1, f"Unsupported pytest_runner result: {type(res).__name__}"
            else:
                pytest_env: dict[str, str] | None = None
                if command_runner is None:
                    pytest_env = dict(os.environ)
                    pp_entries: list[str] = [str(root)]
                    src_dir = root / "src"
                    if src_dir.is_dir() and not (src_dir / "__init__.py").is_file():
                        pp_entries.append(str(src_dir))
                    existing_pp = pytest_env.get("PYTHONPATH", "")
                    if existing_pp:
                        pp_entries.append(existing_pp)
                    pytest_env["PYTHONPATH"] = os.pathsep.join(pp_entries)
                rc, out, err = _run_cmd(
                    [sys.executable, "-m", "pytest", "-q", *selected_list],
                    root,
                    timeout_s=timeout_s,
                    command_runner=command_runner,
                    env=pytest_env,
                )
                detail = (out or err or f"pytest exited {rc}").strip()
            if rc != 0:
                s3_viols.append(
                    SemanticViolation(
                        stage="cone_tests",
                        severity="ERROR",
                        file_path=selected_list[0],
                        symbol=None,
                        message=f"Cone pytest failed (rc={rc}): {detail[:500]}",
                    )
                )

        violations.extend(s3_viols)
        stages["stage3_cone_tests"] = {
            "ok": len(s3_viols) == 0,
            "ran": s3_ran,
            "selected_count": len(selected_tests),
            "violations": len(s3_viols),
        }

        passed = len(violations) == 0
        verdict = "PASS" if passed else "REJECT_ROUTE_TO_REPAIR"
        repair_packet = (
            None
            if passed
            else _build_repair_packet(
                verdict=verdict,
                changed_files=norm_changed,
                cone_files=cone_files,
                stages=stages,
                violations=violations,
                selected_tests=selected_tests,
            )
        )
        return Phase4GateResult(
            passed=passed,
            verdict=verdict,
            changed_files=norm_changed,
            cone_files=cone_files,
            stages=stages,
            violations=tuple(violations),
            selected_tests=selected_tests,
            repair_packet=repair_packet,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
        )
    except Exception as exc:
        err_viol = SemanticViolation(
            stage="gate_error",
            severity="ERROR",
            file_path=norm_changed[0] if norm_changed else ".",
            symbol=None,
            message=f"Phase-4 gate fail-closed exception: {type(exc).__name__}: {exc}",
        )
        violations.append(err_viol)
        stages["gate_error"] = {"ok": False, "error": str(exc)}
        repair_packet = _build_repair_packet(
            verdict="REJECT_ROUTE_TO_REPAIR",
            changed_files=norm_changed,
            cone_files=cone_files,
            stages=stages,
            violations=violations,
            selected_tests=selected_tests,
            error=str(exc),
        )
        return Phase4GateResult(
            passed=False,
            verdict="REJECT_ROUTE_TO_REPAIR",
            changed_files=norm_changed,
            cone_files=cone_files,
            stages=stages,
            violations=tuple(violations),
            selected_tests=selected_tests,
            repair_packet=repair_packet,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
        )


def verify_ast_merge(
    repo_root: str | Path,
    changed_files: Sequence[str],
    **kwargs: Any,
) -> Phase4GateResult:
    """Cross-lane compatibility alias around ``run_phase4_semantic_gate``."""
    return run_phase4_semantic_gate(repo_root, changed_files, **kwargs)


# ---------------------------------------------------------------------------
# Semistructured AST Merge Driver Entrypoint
# ---------------------------------------------------------------------------


def _run_external_driver_merge(
    driver: str,
    rel_path: str,
    base_text: str,
    ours_text: str,
    theirs_text: str,
    *,
    driver_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> tuple[bool, str | None, str | None]:
    ext = os.path.splitext(rel_path)[1] or ".txt"
    with tempfile.TemporaryDirectory(prefix="fractalpus_ast_drv_") as tmp:
        tmp_path = Path(tmp)
        f_base = tmp_path / f"base{ext}"
        f_ours = tmp_path / f"ours{ext}"
        f_theirs = tmp_path / f"theirs{ext}"
        f_out = tmp_path / f"merged{ext}"
        f_base.write_text(base_text, encoding="utf-8")
        f_ours.write_text(ours_text, encoding="utf-8")
        f_theirs.write_text(theirs_text, encoding="utf-8")

        if driver == "mergiraf":
            cmd = [
                shutil.which("mergiraf") or "mergiraf",
                "merge",
                str(f_base),
                str(f_ours),
                str(f_theirs),
                "-o",
                str(f_out),
            ]
        else:
            weave_bin = shutil.which("weave-driver") or shutil.which("weave") or "weave-driver"
            cmd = [weave_bin, str(f_base), str(f_ours), str(f_theirs)]

        rc, out, err = _run_cmd(
            cmd, tmp_path, timeout_s=timeout_s, command_runner=driver_runner
        )
        if rc != 0:
            return False, None, (err or out or f"{driver} exited {rc}").strip()
        if f_out.is_file():
            merged = f_out.read_text(encoding="utf-8", errors="replace")
        elif driver == "weave":
            merged = out if out else f_ours.read_text(encoding="utf-8", errors="replace")
        else:
            merged = out
        if _check_conflict_markers(rel_path, merged):
            return False, None, f"{driver} left conflict markers in '{rel_path}'"
        return True, merged, None


def run_semistructured_ast_merge(
    repo_root: str | Path,
    file_triples: Mapping[str, tuple[str, str, str]],
    *,
    driver: str = "auto",
    changed_files: Sequence[str] | None = None,
    extra_base_snapshots: Mapping[str, str] | None = None,
    extra_ours_snapshots: Mapping[str, str] | None = None,
    extra_theirs_snapshots: Mapping[str, str] | None = None,
    driver_runner: Callable[..., Any] | None = None,
    run_lint_type: bool = True,
    run_cone_tests: bool = True,
    include_always_on_invariants: bool = True,
    command_runner: Callable[..., Any] | None = None,
    pytest_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> SemistructuredMergeResult:
    """Run semistructured AST 3-way merge followed by mandatory fail-closed Phase-4 gate."""
    driver_requested = normalize_ast_merge_driver(driver)
    root = Path(repo_root)
    norm_triples = {_norm_rel(k): v for k, v in file_triples.items()}

    if driver_requested == "off":
        err = "Semistructured AST merge driver is disabled ('off')"
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used="off",
            merged_files=(),
            conflict_files=tuple(sorted(norm_triples)),
            phase4_result=None,
            verdict="REJECT_DRIVER_UNAVAILABLE",
            repair_packet={
                "verdict": "REJECT_DRIVER_UNAVAILABLE",
                "driver_requested": "off",
                "error": err,
            },
            error=err,
        )

    # Resolve driver availability (fail closed for explicit unavailable drivers!)
    if driver_requested == "mergiraf":
        if driver_runner is None and shutil.which("mergiraf") is None:
            err = "Requested AST merge driver 'mergiraf' is not installed on PATH"
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used="unavailable",
                merged_files=(),
                conflict_files=tuple(sorted(norm_triples)),
                phase4_result=None,
                verdict="REJECT_DRIVER_UNAVAILABLE",
                repair_packet={
                    "verdict": "REJECT_DRIVER_UNAVAILABLE",
                    "driver_requested": driver_requested,
                    "error": err,
                },
                error=err,
            )
        driver_used = "mergiraf"
    elif driver_requested == "weave":
        if driver_runner is None and (shutil.which("weave-driver") is None and shutil.which("weave") is None):
            err = "Requested AST merge driver 'weave' is not installed on PATH"
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used="unavailable",
                merged_files=(),
                conflict_files=tuple(sorted(norm_triples)),
                phase4_result=None,
                verdict="REJECT_DRIVER_UNAVAILABLE",
                repair_packet={
                    "verdict": "REJECT_DRIVER_UNAVAILABLE",
                    "driver_requested": driver_requested,
                    "error": err,
                },
                error=err,
            )
        driver_used = "weave"
    else:
        # auto: prefer mergiraf -> weave -> builtin_ast
        if driver_runner is not None:
            driver_used = "mergiraf"
        elif shutil.which("mergiraf") is not None:
            driver_used = "mergiraf"
        elif shutil.which("weave-driver") is not None or shutil.which("weave") is not None:
            driver_used = "weave"
        else:
            driver_used = "builtin_ast"

    merged_contents: dict[str, str] = {}
    conflict_files: list[str] = []
    conflict_reasons: list[str] = []

    for rel_path, (base_text, ours_text, theirs_text) in sorted(norm_triples.items()):
        if driver_used in ("mergiraf", "weave"):
            ok, merged_text, reason = _run_external_driver_merge(
                driver_used,
                rel_path,
                base_text,
                ours_text,
                theirs_text,
                driver_runner=driver_runner,
                timeout_s=timeout_s,
            )
        else:
            ok, merged_text, reason = _builtin_ast_3way_merge(
                rel_path, base_text, ours_text, theirs_text
            )
        if not ok or merged_text is None:
            conflict_files.append(rel_path)
            if reason:
                conflict_reasons.append(reason)
        else:
            merged_contents[rel_path] = merged_text

    if conflict_files:
        err = "; ".join(conflict_reasons) or f"Semistructured merge conflicts in {conflict_files}"
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used=driver_used,
            merged_files=tuple(sorted(merged_contents)),
            conflict_files=tuple(sorted(conflict_files)),
            phase4_result=None,
            verdict="REJECT_MERGE_CONFLICT",
            repair_packet={
                "verdict": "REJECT_MERGE_CONFLICT",
                "driver_used": driver_used,
                "conflict_files": sorted(conflict_files),
                "error": err,
            },
            error=err,
        )

    # Snapshot original files on disk for fail-closed rollback
    originals: dict[str, bytes | None] = {}
    for rel_path in merged_contents:
        target = root / rel_path
        originals[rel_path] = target.read_bytes() if target.is_file() else None

    def _rollback() -> None:
        for rel_path, orig_bytes in originals.items():
            target = root / rel_path
            if orig_bytes is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(orig_bytes)

    try:
        for rel_path, content in merged_contents.items():
            target = root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        all_changed = sorted(
            set(merged_contents) | ({_norm_rel(f) for f in changed_files} if changed_files else set())
        )
        base_snaps = {_norm_rel(k): v for k, v in (extra_base_snapshots or {}).items()}
        ours_snaps = {_norm_rel(k): v for k, v in (extra_ours_snapshots or {}).items()}
        theirs_snaps = {_norm_rel(k): v for k, v in (extra_theirs_snapshots or {}).items()}
        for k, v in norm_triples.items():
            base_snaps[k] = v[0]
            ours_snaps[k] = v[1]
            theirs_snaps[k] = v[2]

        phase4 = run_phase4_semantic_gate(
            root,
            all_changed,
            base_snapshots=base_snaps,
            ours_snapshots=ours_snaps,
            theirs_snapshots=theirs_snaps,
            run_lint_type=run_lint_type,
            run_cone_tests=run_cone_tests,
            include_always_on_invariants=include_always_on_invariants,
            command_runner=command_runner,
            pytest_runner=pytest_runner,
            timeout_s=timeout_s,
        )
        if not phase4.passed:
            _rollback()
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used=driver_used,
                merged_files=tuple(sorted(merged_contents)),
                conflict_files=(),
                phase4_result=phase4,
                verdict="REJECT_ROUTE_TO_REPAIR",
                repair_packet=phase4.repair_packet,
                error="Phase-4 semantic verification gate rejected semistructured merge",
            )

        return SemistructuredMergeResult(
            ok=True,
            driver_requested=driver_requested,
            driver_used=driver_used,
            merged_files=tuple(sorted(merged_contents)),
            conflict_files=(),
            phase4_result=phase4,
            verdict="MERGED_VERIFIED",
            repair_packet=None,
            error=None,
        )
    except Exception as exc:
        _rollback()
        err = f"Semistructured merge fail-closed error: {type(exc).__name__}: {exc}"
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used=driver_used,
            merged_files=(),
            conflict_files=tuple(sorted(norm_triples)),
            phase4_result=None,
            verdict="REJECT_ROUTE_TO_REPAIR",
            repair_packet={
                "verdict": "REJECT_ROUTE_TO_REPAIR",
                "driver_used": driver_used,
                "error": err,
            },
            error=err,
        )


def resolve_git_conflicts_semantically(
    repo_root: str | Path,
    *,
    driver: str = "auto",
    stage_resolved: bool = False,
    run_lint_type: bool = False,
    run_cone_tests: bool = True,
    include_always_on_invariants: bool = False,
    command_runner: Callable[..., Any] | None = None,
    pytest_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> SemistructuredMergeResult:
    """Resolve real git merge conflicts using semistructured AST merge + fail-closed Phase-4 gate."""
    driver_requested = normalize_ast_merge_driver(driver)
    root = Path(repo_root)

    def _git(args: list[str]) -> tuple[int, str, str]:
        return _run_cmd(
            ["git", *args], root, timeout_s=timeout_s, command_runner=command_runner
        )

    def _git_lines(args: list[str]) -> list[str]:
        rc, out, _err = _git(args)
        if rc != 0:
            return []
        return [_norm_rel(ln) for ln in out.splitlines() if _norm_rel(ln)]

    def _git_show(spec: str) -> tuple[bool, str]:
        rc, out, _err = _git(["show", spec])
        if rc != 0:
            return False, ""
        return True, out

    def _git_show_optional(spec: str) -> str:
        ok, text = _git_show(spec)
        return text if ok else ""

    unmerged_files = sorted(set(_git_lines(["diff", "--name-only", "--diff-filter=U"])))

    rc_mh, out_mh, _ = _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"])
    has_merge_head = rc_mh == 0 and bool(out_mh.strip())
    merge_base: str | None = None
    if has_merge_head:
        rc_mb, out_mb, _ = _git(["merge-base", "HEAD", "MERGE_HEAD"])
        if rc_mb == 0 and out_mb.strip():
            merge_base = out_mb.strip()

    other_changed: set[str] = set()
    other_changed.update(_git_lines(["diff", "--name-only", "HEAD"]))
    other_changed.update(_git_lines(["diff", "--cached", "--name-only"]))
    if has_merge_head and merge_base:
        other_changed.update(_git_lines(["diff", "--name-only", f"{merge_base}..HEAD"]))
        other_changed.update(_git_lines(["diff", "--name-only", f"{merge_base}..MERGE_HEAD"]))
    other_changed -= set(unmerged_files)

    extra_base: dict[str, str] = {}
    extra_ours: dict[str, str] = {}
    extra_theirs: dict[str, str] = {}

    if unmerged_files:
        file_triples: dict[str, tuple[str, str, str]] = {}
        extract_errors: list[str] = []
        for rel in unmerged_files:
            ok1, b_txt = _git_show(f":1:{rel}")
            ok2, o_txt = _git_show(f":2:{rel}")
            ok3, t_txt = _git_show(f":3:{rel}")
            if not (ok1 and ok2 and ok3):
                missing_stages = [
                    name
                    for ok_flag, name in ((ok1, ":1 (base)"), (ok2, ":2 (ours)"), (ok3, ":3 (theirs)"))
                    if not ok_flag
                ]
                extract_errors.append(
                    f"Failed to extract git index stage(s) {', '.join(missing_stages)} for '{rel}'"
                )
            else:
                file_triples[rel] = (b_txt, o_txt, t_txt)

        if extract_errors:
            err = "; ".join(extract_errors)
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used="builtin_ast" if driver_requested == "auto" else driver_requested,
                merged_files=(),
                conflict_files=tuple(unmerged_files),
                phase4_result=None,
                verdict="REJECT_MERGE_CONFLICT",
                repair_packet={
                    "verdict": "REJECT_MERGE_CONFLICT",
                    "conflict_files": list(unmerged_files),
                    "error": err,
                },
                error=err,
            )

        if has_merge_head and merge_base:
            for rel in sorted(other_changed):
                extra_base[rel] = _git_show_optional(f"{merge_base}:{rel}")
                extra_ours[rel] = _git_show_optional(f"HEAD:{rel}")
                extra_theirs[rel] = _git_show_optional(f"MERGE_HEAD:{rel}")

        result = run_semistructured_ast_merge(
            root,
            file_triples,
            driver=driver_requested,
            changed_files=sorted(other_changed),
            extra_base_snapshots=extra_base or None,
            extra_ours_snapshots=extra_ours or None,
            extra_theirs_snapshots=extra_theirs or None,
            run_lint_type=run_lint_type,
            run_cone_tests=run_cone_tests,
            include_always_on_invariants=include_always_on_invariants,
            command_runner=command_runner,
            pytest_runner=pytest_runner,
            timeout_s=timeout_s,
        )
        if result.ok and stage_resolved and result.merged_files:
            rc_add, out_add, err_add = _git(["add", "--", *result.merged_files])
            if rc_add != 0:
                err = f"git add failed after verified merge (rc={rc_add}): {(err_add or out_add).strip()}"
                return SemistructuredMergeResult(
                    ok=False,
                    driver_requested=result.driver_requested,
                    driver_used=result.driver_used,
                    merged_files=result.merged_files,
                    conflict_files=(),
                    phase4_result=result.phase4_result,
                    verdict="REJECT_ROUTE_TO_REPAIR",
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "error": err,
                    },
                    error=err,
                )
        return result

    # No unmerged files: verify merge delta via Phase-4 gate
    changed_set: set[str] = set()
    if has_merge_head and merge_base:
        changed_set.update(_git_lines(["diff", "--name-only", f"{merge_base}..HEAD"]))
        changed_set.update(_git_lines(["diff", "--name-only", f"{merge_base}..MERGE_HEAD"]))
        changed_set.update(_git_lines(["diff", "--cached", "--name-only"]))
        changed_set.update(_git_lines(["diff", "--name-only"]))
        for rel in sorted(changed_set):
            extra_base[rel] = _git_show_optional(f"{merge_base}:{rel}")
            extra_ours[rel] = _git_show_optional(f"HEAD:{rel}")
            extra_theirs[rel] = _git_show_optional(f"MERGE_HEAD:{rel}")
    else:
        rc_par, out_par, _ = _git(["rev-list", "--parents", "-n", "1", "HEAD"])
        parents = out_par.strip().split() if rc_par == 0 else []
        if len(parents) >= 3:
            changed_set.update(_git_lines(["diff", "--name-only", "HEAD^1..HEAD"]))
            changed_set.update(_git_lines(["diff", "--name-only", "HEAD^2..HEAD"]))
            rc_mb2, out_mb2, _ = _git(["merge-base", "HEAD^1", "HEAD^2"])
            mb2 = out_mb2.strip() if rc_mb2 == 0 and out_mb2.strip() else "HEAD^1"
            for rel in sorted(changed_set):
                extra_base[rel] = _git_show_optional(f"{mb2}:{rel}")
                extra_ours[rel] = _git_show_optional(f"HEAD^1:{rel}")
                extra_theirs[rel] = _git_show_optional(f"HEAD^2:{rel}")
        else:
            changed_set.update(_git_lines(["diff", "--cached", "--name-only"]))
            changed_set.update(_git_lines(["diff", "--name-only"]))

    sorted_changed = tuple(sorted(changed_set))
    phase4 = run_phase4_semantic_gate(
        root,
        sorted_changed,
        base_snapshots=extra_base or None,
        ours_snapshots=extra_ours or None,
        theirs_snapshots=extra_theirs or None,
        run_lint_type=run_lint_type,
        run_cone_tests=run_cone_tests,
        include_always_on_invariants=include_always_on_invariants,
        command_runner=command_runner,
        pytest_runner=pytest_runner,
        timeout_s=timeout_s,
    )
    return SemistructuredMergeResult(
        ok=phase4.passed,
        driver_requested=driver_requested,
        driver_used="builtin_ast" if driver_requested == "auto" else driver_requested,
        merged_files=sorted_changed,
        conflict_files=(),
        phase4_result=phase4,
        verdict="MERGED_VERIFIED" if phase4.passed else "REJECT_ROUTE_TO_REPAIR",
        repair_packet=phase4.repair_packet,
        error=None if phase4.passed else "Phase-4 semantic verification gate rejected merge",
    )
