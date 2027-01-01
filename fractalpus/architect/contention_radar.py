"""Polyglot Amdahl contention radar for Fractalpus Architect (Issue #1920).

Pure Python 3.10+ stdlib scanner that identifies monolithic dispatch hubs,
high fan-in modules, and git co-modification hotspots that serialize parallel
swarm execution. Read-only and bounded for fast execution (<5s).
"""

from __future__ import annotations

import fnmatch
import math
import os
import posixpath
import re
import shutil
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from fractalpus.architect._source_paths import _path_within_root

SCHEMA_VERSION = "1.0"
MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MB cap per file
MAX_SYMBOLS_PER_FILE = 40
MAX_CO_MOD_PARTNERS = 5
MAX_CELLS = 6

EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".gd": "gdscript",
    ".tscn": "gdscript",
    ".blood": "blood",
}

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".worktrees",
        "worktrees",
        "node_modules",
        ".venv",
        "venv",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".next",
        ".tox",
        ".ops",
        ".godot",
        ".import",
        ".blood",
    }
)

TEST_DIRS: frozenset[str] = frozenset({"tests", "test", "__tests__"})

TEST_FILE_PATTERNS: tuple[str, ...] = (
    "test_*.py",
    "*_test.py",
    "*.test.*",
    "*.spec.*",
    "*_test.go",
)

# Linear regexes only (no nested quantifiers / catastrophic backtracking).
_PY_DEF_RE = re.compile(r"^(?:(async\s+def)|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_PY_IMPORT_RE = re.compile(r"^(?:from\s+([A-Za-z0-9_.]+)\s+import\s+(.*)|import\s+([A-Za-z0-9_.,\s]+))")
_PY_IMPORTLIB_RE = re.compile(r"""importlib\.import_module\(\s*['"]([A-Za-z0-9_.]+)['"]\s*\)""")
_PY_DICT_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\s*:[^=]+)?\s*=\s*\{")

_JS_DEF_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(function|class|interface|type|enum|const)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+[^'"]*?\s+from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\s+['"]([^'"]+)['"])"""
)

_RS_DEF_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(fn|struct|enum|trait|impl|mod)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_RS_IMPORT_RE = re.compile(r"^(?:pub\s+)?(?:use|mod)\s+([A-Za-z0-9_:]+)")

_GO_FUNC_RE = re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_GO_TYPE_RE = re.compile(r"^type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface)\b")
_GO_SINGLE_IMPORT_RE = re.compile(r'^import\s+(?:[A-Za-z_][A-Za-z0-9_]*\s+)?"([^"]+)"')
_GO_QUOTED_RE = re.compile(r'"([^"]+)"')

# GDScript & Godot scene (.tscn) linear regexes.
_GD_CLASS_NAME_RE = re.compile(r"^class_name\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_FUNC_RE = re.compile(r"^(?:static\s+)?func\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_SIGNAL_RE = re.compile(r"^signal\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_ENUM_RE = re.compile(r"^enum\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_CLASS_RE = re.compile(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_CONST_RE = re.compile(r"^const\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_PRELOAD_LOAD_RE = re.compile(r"""\b(?:preload|load)\(\s*['"]([^'"]+)['"]\s*\)""")
_GD_EXTENDS_PATH_RE = re.compile(r"""^extends\s+['"]([^'"]+)['"]""")
_GD_EXTENDS_NAME_RE = re.compile(r"^extends\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_TYPE_REF_RE = re.compile(r"(?::|->|\bis\b|\bas\b)\s*([A-Z][A-Za-z0-9_]*)\b")
_GD_STATIC_REF_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.[A-Za-z_][A-Za-z0-9_]*\b")
_GD_MATCH_HEAD_RE = re.compile(r"^match\b.*:$")

_TSCN_NODE_RE = re.compile(r"""^\[node\b[^\]]*\bname\s*=\s*["']([^"']+)["']""")
_TSCN_SUB_RES_RE = re.compile(r"""^\[sub_resource\b[^\]]*\bid\s*=\s*["']([^"']+)["']""")
_TSCN_EXT_RES_PATH_RE = re.compile(r"""^\[ext_resource\b[^\]]*\bpath\s*=\s*["']([^"']+)["']""")

# Blood (including v0.0.23) linear regexes.
_BL_NAMESPACE_RE = re.compile(r"^(?:pub\s+)?namespace\s+([A-Za-z_][A-Za-z0-9_.]*)\b")
_BL_DECL_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+|priv\s+)?(?:shareable\s+)?"
    r"(service|effect|handler|layer|fn|struct|enum|trait|impl|mod|package)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\b"
)
_BL_USE_RE = re.compile(r"^(?:pub\s+)?use\s+([A-Za-z0-9_:.]+)(?:::\{([^}]*)\})?")
_BL_IMPORT_RE = re.compile(r"^(?:pub\s+)?import\s+([A-Za-z0-9_.:/\-]+)")
_BL_MOD_RE = re.compile(r"^(?:pub\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_BL_NEEDS_BRACE_RE = re.compile(r"\bneeds\s*\{([^}]*)\}")
_BL_NEEDS_SINGLE_RE = re.compile(r"\bneeds\s+([A-Za-z_][A-Za-z0-9_.]*)")
_BL_PKG_ENTRY_RE = re.compile(r"""^\s*entry\s*:\s*["']([^"']+)["']""")
_BL_PKG_MODULES_RE = re.compile(r"""^\s*modules\s*:\s*\[([^\]]*)\]""")
_BL_PKG_DEPS_START_RE = re.compile(r"^\s*(?:deps|dependencies)\s*(?::\s*\[|[:=]\s*\{|\{)")
_BL_DOTTED_REF_RE = re.compile(
    r"\b([a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+)\.[A-Za-z_][A-Za-z0-9_]*\b"
)

_DISPATCH_NAME_RE = re.compile(
    r"\b(?:dispatch|router|routes|handlers|commands|registry|subcommands)\b",
    re.IGNORECASE,
)
_SWITCH_OR_ELIF_RE = re.compile(r"^\s*(?:elif\s+|case\s+[^:\n]+:|switch\s+)")


def _is_test_file(filename: str) -> bool:
    lower = filename.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in TEST_FILE_PATTERNS)


def _walk_source_files(
    root: Path,
    exclude_tests: bool,
    godot_roots: list[str] | None = None,
) -> list[tuple[str, Path, str]]:
    """Return list of (posix_rel_path, abs_path, language)."""
    results: list[tuple[str, Path, str]] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and (not exclude_tests or d not in TEST_DIRS)
            and _path_within_root(root, Path(dirpath) / d)
        ]
        if godot_roots is not None and "project.godot" in filenames:
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            godot_roots.append("" if rel_dir == "." else rel_dir)
        for fname in filenames:
            if exclude_tests and _is_test_file(fname):
                continue
            ext = os.path.splitext(fname)[1].lower()
            lang = EXT_TO_LANG.get(ext)
            if lang is None:
                continue
            abs_path = Path(dirpath) / fname
            if not _path_within_root(root, abs_path):
                continue
            rel_posix = abs_path.relative_to(root).as_posix()
            results.append((rel_posix, abs_path, lang))
    if godot_roots is not None:
        godot_roots.sort(key=len, reverse=True)
    return results


def _read_text_capped(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_FILE_BYTES)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _count_code_lines(lines: list[str], lang: str) -> int:
    count = 0
    comment_prefix = "#" if lang in ("python", "gdscript") else "//"
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(comment_prefix):
            continue
        count += 1
    return count


def _strip_line_comment(line: str, marker: str) -> str:
    """Strip a line comment marker outside single/double-quoted strings (O(n))."""
    if marker not in line:
        return line
    quote: str | None = None
    escaped = False
    mlen = len(marker)
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif line[i : i + mlen] == marker:
                return line[:i]
        i += 1
    return line


def _estimate_end_lines(symbols: list[dict[str, Any]], total_lines: int) -> list[dict[str, Any]]:
    for i, sym in enumerate(symbols):
        if sym.get("end_line"):
            continue
        if i + 1 < len(symbols):
            sym["end_line"] = max(sym["start_line"], symbols[i + 1]["start_line"] - 1)
        else:
            sym["end_line"] = max(sym["start_line"], total_lines)
    return symbols


def _add_py_from_names(imports: set[str], pkg: str, names_fragment: str) -> None:
    cleaned = names_fragment.split("#", 1)[0].replace("(", " ").replace(")", " ")
    for raw_item in cleaned.split(","):
        item = raw_item.strip()
        if not item or item == "*":
            continue
        name = item.split()[0].rstrip("\\")
        if not name or name == "*" or not name.isidentifier():
            continue
        if pkg:
            imports.add(f"{pkg}.{name}")
        imports.add(name)


def _add_py_importlib_matches(imports: set[str], line: str) -> None:
    if "importlib.import_module" not in line:
        return
    for mm in _PY_IMPORTLIB_RE.finditer(line):
        mod = mm.group(1).lstrip(".")
        if mod:
            imports.add(mod)
            imports.add(mod.split(".")[-1])


def _analyze_python(text: str, lines: list[str]) -> tuple[list[dict[str, Any]], int, set[str], bool]:
    symbols: list[dict[str, Any]] = []
    imports: set[str] = set()
    is_hub = False
    elif_count = 0
    total_lines = len(lines)

    # Lightweight column-0 dict-literal tracking for dispatch-table detection.
    in_dict = False
    dict_is_dispatch_name = False
    dict_entries = 0
    # Multiline parenthesized `from <pkg> import (...)` tracking.
    from_import_pkg: str | None = None

    for idx, line in enumerate(lines, start=1):
        if not line:
            continue

        if from_import_pkg is not None:
            stripped_imp = line.lstrip()
            if not stripped_imp or stripped_imp[0] == "#":
                continue
            code_part = stripped_imp.split("#", 1)[0]
            _add_py_from_names(imports, from_import_pkg, code_part)
            if ")" in code_part:
                from_import_pkg = None
            continue

        ch0 = line[0]
        if ch0 in (" ", "\t"):
            stripped = line.lstrip()
            if not stripped or stripped[0] == "#":
                continue
            _add_py_importlib_matches(imports, stripped)
            if stripped.startswith(("elif ", "switch ")) or (
                stripped.startswith("case ") and ":" in stripped
            ):
                elif_count += 1
            if in_dict and ":" in stripped:
                dict_entries += 1
                if dict_entries >= 12 or (dict_is_dispatch_name and dict_entries >= 6):
                    is_hub = True
                    in_dict = False
            continue

        if ch0 == "#":
            continue

        _add_py_importlib_matches(imports, line)

        if in_dict:
            if ch0 == "}":
                if dict_entries >= 12 or (dict_is_dispatch_name and dict_entries >= 6):
                    is_hub = True
                in_dict = False
                continue
            if line.startswith(("def ", "async ", "class ", "import ", "from ")):
                in_dict = False
            elif ":" in line:
                dict_entries += 1
                if dict_entries >= 12 or (dict_is_dispatch_name and dict_entries >= 6):
                    is_hub = True
                    in_dict = False
                continue

        if line.startswith(("def ", "async ", "class ")):
            m = _PY_DEF_RE.match(line)
            if m:
                if ch0 == "c":
                    kind = "class"
                elif m.group(1):
                    kind = "async_function"
                else:
                    kind = "function"
                symbols.append(
                    {"name": m.group(2), "kind": kind, "start_line": idx, "end_line": 0}
                )
            continue

        if line.startswith(("import ", "from ")):
            im = _PY_IMPORT_RE.match(line)
            if im:
                from_mod = im.group(1)
                if from_mod:
                    mod = from_mod.lstrip(".")
                    if mod:
                        imports.add(mod)
                        imports.add(mod.split(".")[0])
                    names_part = (im.group(2) or "").split("#", 1)[0]
                    _add_py_from_names(imports, mod, names_part)
                    if "(" in names_part and ")" not in names_part:
                        from_import_pkg = mod
                else:
                    for part in im.group(3).split(","):
                        mod = part.strip().split(" ")[0]
                        if mod:
                            imports.add(mod)
                            imports.add(mod.split(".")[0])
            continue

        if not is_hub and "=" in line and "{" in line:
            dm = _PY_DICT_ASSIGN_RE.match(line)
            if dm:
                is_disp_name = bool(_DISPATCH_NAME_RE.search(dm.group(1)))
                after_brace = line[dm.end() :]
                close_pos = after_brace.find("}")
                if close_pos != -1:
                    entries = after_brace[:close_pos].count(":")
                    if entries >= 12 or (is_disp_name and entries >= 6):
                        is_hub = True
                else:
                    in_dict = True
                    dict_is_dispatch_name = is_disp_name
                    dict_entries = after_brace.count(":")

    _estimate_end_lines(symbols, total_lines)
    if not is_hub and elif_count >= 8:
        is_hub = True
    return symbols, len(symbols), imports, is_hub


def _analyze_js_ts(lines: list[str]) -> tuple[list[dict[str, Any]], int, set[str], bool]:
    symbols: list[dict[str, Any]] = []
    imports: set[str] = set()
    switch_count = 0

    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if _SWITCH_OR_ELIF_RE.match(stripped):
            switch_count += 1
        m = _JS_DEF_RE.match(line)
        if m:
            symbols.append({"name": m.group(2), "kind": m.group(1), "start_line": idx, "end_line": 0})
        for im in _JS_IMPORT_RE.finditer(line):
            spec = im.group(1) or im.group(2) or im.group(3)
            if spec:
                imports.add(spec)

    _estimate_end_lines(symbols, len(lines))
    is_hub = switch_count >= 8
    return symbols, len(symbols), imports, is_hub


def _analyze_rust(lines: list[str]) -> tuple[list[dict[str, Any]], int, set[str], bool]:
    symbols: list[dict[str, Any]] = []
    imports: set[str] = set()
    match_arms = 0

    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if "=>" in stripped and not stripped.startswith("//"):
            match_arms += 1
        m = _RS_DEF_RE.match(line)
        if m:
            symbols.append({"name": m.group(2), "kind": m.group(1), "start_line": idx, "end_line": 0})
            continue
        im = _RS_IMPORT_RE.match(line)
        if im:
            imports.add(im.group(1))

    _estimate_end_lines(symbols, len(lines))
    is_hub = match_arms >= 10
    return symbols, len(symbols), imports, is_hub


def _analyze_go(lines: list[str]) -> tuple[list[dict[str, Any]], int, set[str], bool]:
    symbols: list[dict[str, Any]] = []
    imports: set[str] = set()
    in_import_block = False
    case_count = 0

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if _SWITCH_OR_ELIF_RE.match(stripped):
            case_count += 1
        if in_import_block:
            if stripped.startswith(")"):
                in_import_block = False
            else:
                qm = _GO_QUOTED_RE.search(stripped)
                if qm:
                    imports.add(qm.group(1))
            continue
        if stripped == "import (":
            in_import_block = True
            continue
        sm = _GO_SINGLE_IMPORT_RE.match(stripped)
        if sm:
            imports.add(sm.group(1))
            continue
        fm = _GO_FUNC_RE.match(line)
        if fm:
            symbols.append({"name": fm.group(1), "kind": "func", "start_line": idx, "end_line": 0})
            continue
        tm = _GO_TYPE_RE.match(line)
        if tm:
            symbols.append({"name": tm.group(1), "kind": tm.group(2), "start_line": idx, "end_line": 0})

    _estimate_end_lines(symbols, len(lines))
    is_hub = case_count >= 8
    return symbols, len(symbols), imports, is_hub


def _analyze_gdscript(
    lines: list[str],
    *,
    is_scene: bool = False,
) -> tuple[list[dict[str, Any]], int, set[str], bool]:
    """Analyze a GDScript (.gd) file or Godot scene (.tscn) file."""
    symbols: list[dict[str, Any]] = []
    imports: set[str] = set()

    if is_scene:
        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped.startswith("["):
                continue
            em = _TSCN_EXT_RES_PATH_RE.match(stripped)
            if em:
                imports.add(em.group(1))
                continue
            nm = _TSCN_NODE_RE.match(stripped)
            if nm:
                symbols.append(
                    {"name": nm.group(1), "kind": "node", "start_line": idx, "end_line": 0}
                )
                continue
            sm = _TSCN_SUB_RES_RE.match(stripped)
            if sm:
                symbols.append(
                    {"name": sm.group(1), "kind": "sub_resource", "start_line": idx, "end_line": 0}
                )
        _estimate_end_lines(symbols, len(lines))
        return symbols, len(symbols), imports, False

    elif_count = 0
    match_arms = 0
    # Stack of [match_indent, arm_indent] for tracking indented match arms.
    match_stack: list[list[int | None]] = []

    for idx, line in enumerate(lines, start=1):
        code = _strip_line_comment(line, "#")
        stripped = code.strip()
        if not stripped:
            continue

        indent = len(code) - len(code.lstrip(" \t"))
        while match_stack and indent <= (match_stack[-1][0] or 0):
            match_stack.pop()

        if match_stack:
            top = match_stack[-1]
            match_indent = top[0] or 0
            if indent > match_indent:
                if top[1] is None:
                    top[1] = indent
                if indent == top[1] and ":" in stripped:
                    match_arms += 1

        if _GD_MATCH_HEAD_RE.match(stripped):
            match_stack.append([indent, None])
        elif stripped.startswith("elif "):
            elif_count += 1

        # Dependencies: preload/load paths.
        if "preload(" in code or "load(" in code:
            for pm in _GD_PRELOAD_LOAD_RE.finditer(code):
                path = pm.group(1).strip()
                if path:
                    imports.add(path)

        # extends path or class name.
        if stripped.startswith("extends "):
            ep = _GD_EXTENDS_PATH_RE.match(stripped)
            if ep:
                imports.add(ep.group(1).strip())
            else:
                en = _GD_EXTENDS_NAME_RE.match(stripped)
                if en:
                    imports.add(en.group(1))

        # Type and static references to repo-declared class_name identifiers.
        for tm in _GD_TYPE_REF_RE.finditer(code):
            imports.add(tm.group(1))
        for sr in _GD_STATIC_REF_RE.finditer(code):
            imports.add(sr.group(1))

        # Symbol declarations.
        for regex, kind in (
            (_GD_CLASS_NAME_RE, "class_name"),
            (_GD_FUNC_RE, "func"),
            (_GD_SIGNAL_RE, "signal"),
            (_GD_ENUM_RE, "enum"),
            (_GD_CLASS_RE, "class"),
            (_GD_CONST_RE, "const"),
        ):
            m = regex.match(stripped)
            if m:
                symbols.append(
                    {"name": m.group(1), "kind": kind, "start_line": idx, "end_line": 0}
                )
                break

    _estimate_end_lines(symbols, len(lines))
    is_hub = elif_count >= 8 or match_arms >= 8
    return symbols, len(symbols), imports, is_hub


def _add_blood_effect(imports: set[str], raw_effect: str) -> None:
    eff = raw_effect.strip()
    if not eff:
        return
    imports.add(eff)
    if "." in eff:
        imports.add(eff.replace(".", "/"))
        imports.add(eff.split(".")[-1])


def _analyze_blood(lines: list[str]) -> tuple[list[dict[str, Any]], int, set[str], bool]:
    """Analyze a Blood source file (including v0.0.23 and package.blood manifests)."""
    symbols: list[dict[str, Any]] = []
    imports: set[str] = set()
    match_arms = 0
    in_deps_block = False
    deps_close_char = ""

    for idx, line in enumerate(lines, start=1):
        code = _strip_line_comment(line, "//")
        stripped = code.strip()
        if not stripped:
            continue

        if "=>" in stripped:
            match_arms += 1

        # Track package.blood deps/dependencies block.
        if in_deps_block:
            if deps_close_char and deps_close_char in stripped:
                in_deps_block = False
                before_close = stripped.split(deps_close_char, 1)[0]
                for qm in _GO_QUOTED_RE.finditer(before_close):
                    val = qm.group(1).strip()
                    if val:
                        imports.add(val)
                        if "." in val:
                            imports.add(val.replace(".", "/"))
                continue
            for qm in _GO_QUOTED_RE.finditer(stripped):
                val = qm.group(1).strip()
                if val:
                    imports.add(val)
                    if "." in val:
                        imports.add(val.replace(".", "/"))
            if ":" in stripped and not stripped.startswith(('"', "'")):
                key = stripped.split(":", 1)[0].strip()
                if key and key.isidentifier():
                    imports.add(key)
            continue

        # package.blood entry / modules / deps declarations.
        em = _BL_PKG_ENTRY_RE.match(code)
        if em:
            entry = em.group(1).strip()
            if entry:
                imports.add(entry)
                if "." in entry:
                    imports.add(entry.replace(".", "/"))
        mm = _BL_PKG_MODULES_RE.match(code)
        if mm:
            for qm in _GO_QUOTED_RE.finditer(mm.group(1)):
                mod = qm.group(1).strip()
                if mod:
                    imports.add(mod)
                    if "." in mod:
                        imports.add(mod.replace(".", "/"))
        elif _BL_PKG_DEPS_START_RE.match(code):
            if "[" in stripped:
                after = stripped.split("[", 1)[1]
                if "]" in after:
                    for qm in _GO_QUOTED_RE.finditer(after.split("]", 1)[0]):
                        val = qm.group(1).strip()
                        if val:
                            imports.add(val)
                else:
                    in_deps_block = True
                    deps_close_char = "]"
            elif "{" in stripped:
                after = stripped.split("{", 1)[1]
                if "}" in after:
                    for qm in _GO_QUOTED_RE.finditer(after.split("}", 1)[0]):
                        val = qm.group(1).strip()
                        if val:
                            imports.add(val)
                else:
                    in_deps_block = True
                    deps_close_char = "}"

        # namespace declaration (record as symbol, not as import).
        nsm = _BL_NAMESPACE_RE.match(stripped)
        if nsm:
            symbols.append(
                {"name": nsm.group(1), "kind": "namespace", "start_line": idx, "end_line": 0}
            )
            continue

        # use / import / mod statements.
        um = _BL_USE_RE.match(stripped)
        if um:
            base = um.group(1).strip().rstrip(":")
            if base:
                imports.add(base)
                if "::" in base:
                    imports.add(base.replace("::", "/"))
                if "." in base:
                    imports.add(base.replace(".", "/"))
            braced = um.group(2)
            if braced:
                for raw_item in braced.split(","):
                    item = raw_item.strip().split(" ")[0].strip()
                    if not item or item == "*":
                        continue
                    imports.add(item)
                    if base:
                        full = f"{base}::{item}"
                        imports.add(full)
                        imports.add(full.replace("::", "/"))
            continue

        im = _BL_IMPORT_RE.match(stripped)
        if im:
            target = im.group(1).strip()
            if target:
                imports.add(target)
                if "." in target:
                    imports.add(target.replace(".", "/"))
                if "::" in target:
                    imports.add(target.replace("::", "/"))
            continue

        mdm = _BL_MOD_RE.match(stripped)
        if mdm:
            mod_name = mdm.group(1)
            symbols.append({"name": mod_name, "kind": "mod", "start_line": idx, "end_line": 0})
            imports.add(mod_name)
            continue

        # Effect annotations: `needs { A, B }` and `needs A`.
        if "needs" in code:
            found_brace = False
            for nbm in _BL_NEEDS_BRACE_RE.finditer(code):
                found_brace = True
                for raw_eff in nbm.group(1).split(","):
                    _add_blood_effect(imports, raw_eff)
            if not found_brace:
                for nsm_eff in _BL_NEEDS_SINGLE_RE.finditer(code):
                    _add_blood_effect(imports, nsm_eff.group(1))

        # Dotted namespace references in code (e.g. bus_comms.envelope.CommsEnvelopeV1).
        if "." in code:
            for dm in _BL_DOTTED_REF_RE.finditer(code):
                prefix = dm.group(1)
                parts = prefix.split(".")
                for end in range(2, len(parts) + 1):
                    sub = ".".join(parts[:end])
                    imports.add(sub)
                    imports.add(sub.replace(".", "/"))

        # Symbol declarations.
        decl = _BL_DECL_RE.match(stripped)
        if decl:
            symbols.append(
                {"name": decl.group(2), "kind": decl.group(1), "start_line": idx, "end_line": 0}
            )

    _estimate_end_lines(symbols, len(lines))
    is_hub = match_arms >= 10
    return symbols, len(symbols), imports, is_hub


def _discover_godot_roots(root: Path) -> list[str]:
    """Discover directories containing project.godot, returning POSIX relative dirs."""
    godot_roots: list[str] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and _path_within_root(root, Path(dirpath) / d)
        ]
        if "project.godot" in filenames:
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            godot_roots.append("" if rel_dir == "." else rel_dir)
    godot_roots.sort(key=len, reverse=True)
    return godot_roots


def _build_module_index(
    rel_paths: list[str],
    *,
    gd_class_to_file: dict[str, set[str]] | None = None,
    blood_symbol_to_files: dict[str, set[str]] | None = None,
    godot_roots: list[str] | None = None,
) -> dict[str, set[str]]:
    """Map lightweight import tokens (stems / dotted names / symbols) to candidate rel paths."""
    index: dict[str, set[str]] = defaultdict(set)
    for rel in rel_paths:
        base = posixpath.basename(rel)
        stem, ext = posixpath.splitext(base)
        no_ext = posixpath.splitext(rel)[0]
        dotted = no_ext.replace("/", ".")
        index[dotted].add(rel)
        index[no_ext].add(rel)
        if ext.lower() in (".gd", ".tscn"):
            index[rel].add(rel)
        if stem == "__init__":
            pkg = posixpath.dirname(rel)
            if pkg:
                index[pkg.replace("/", ".")].add(rel)
                index[pkg].add(rel)
                index[posixpath.basename(pkg)].add(rel)
        elif ext.lower() == ".blood" and stem == "mod":
            pkg = posixpath.dirname(rel)
            if pkg:
                index[pkg.replace("/", ".")].add(rel)
                index[pkg].add(rel)
                index[posixpath.basename(pkg)].add(rel)
        elif len(stem) >= 4:
            index[stem].add(rel)

        if ext.lower() == ".blood":
            parts = no_ext.split("/")
            if "src" in parts:
                src_idx = parts.index("src")
                if src_idx + 1 < len(parts):
                    after_src = "/".join(parts[src_idx + 1 :])
                    index[after_src].add(rel)
                    index[after_src.replace("/", ".")].add(rel)

    if gd_class_to_file:
        for cls_name, paths in gd_class_to_file.items():
            index[cls_name].update(paths)

    if blood_symbol_to_files:
        for sym_name, paths in blood_symbol_to_files.items():
            index[sym_name].update(paths)

    return index


def _ordered_godot_roots(src: str, godot_roots: list[str] | None) -> list[str]:
    roots = godot_roots or []
    ancestors: list[str] = []
    others: list[str] = []
    for groot in roots:
        if not groot:
            ancestors.append(groot)
        elif src == groot or src.startswith(groot + "/"):
            ancestors.append(groot)
        else:
            others.append(groot)
    ancestors.sort(key=len, reverse=True)
    result = ancestors + others
    if "" not in result:
        result.append("")
    return result


def _resolve_fan_in(
    files_imports: dict[str, set[str]],
    module_index: dict[str, set[str]],
    *,
    godot_roots: list[str] | None = None,
    rel_paths_set: set[str] | None = None,
) -> dict[str, int]:
    fan_in: dict[str, int] = defaultdict(int)
    for src, raw_imports in files_imports.items():
        targets: set[str] = set()
        src_dir = posixpath.dirname(src)
        for imp in raw_imports:
            raw = imp.strip().replace("\\", "/")
            if not raw:
                continue

            candidates: set[str] = set()

            # Godot res:// resolution (preferring nearest ancestor project.godot).
            if raw.startswith("res://"):
                res_rel = posixpath.normpath(raw[len("res://") :].lstrip("/"))
                for groot in _ordered_godot_roots(src, godot_roots):
                    cand = posixpath.join(groot, res_rel) if groot else res_rel
                    if (rel_paths_set is not None and cand in rel_paths_set) or (
                        cand in module_index
                    ):
                        if rel_paths_set is not None and cand in rel_paths_set:
                            candidates.add(cand)
                        else:
                            candidates.update(module_index[cand])
                        break
            else:
                # Relative GDScript / scene path.
                lower_raw = raw.lower()
                if lower_raw.endswith((".gd", ".tscn")):
                    rel_cand = posixpath.normpath(
                        posixpath.join(src_dir, raw) if src_dir else raw
                    )
                    if rel_paths_set is not None and rel_cand in rel_paths_set:
                        candidates.add(rel_cand)
                    elif rel_cand in module_index:
                        candidates.update(module_index[rel_cand])

                cleaned = raw.lstrip("./")
                if cleaned.startswith("crate::"):
                    cleaned = cleaned[len("crate::") :]
                elif cleaned.startswith("pkg::"):
                    cleaned = cleaned[len("pkg::") :]

                probe_keys = [cleaned]
                if "::" in cleaned:
                    probe_keys.append(cleaned.replace("::", "/"))
                    probe_keys.append(cleaned.replace("::", "."))
                if "." in cleaned and not lower_raw.endswith((".gd", ".tscn")):
                    probe_keys.append(cleaned.replace(".", "/"))

                # Exact lookup across normalized keys and sibling directory.
                for key in probe_keys:
                    if key in module_index:
                        candidates.update(module_index[key])
                    if src_dir:
                        sib = posixpath.normpath(posixpath.join(src_dir, key))
                        if sib in module_index:
                            candidates.update(module_index[sib])
                        sib_src = posixpath.normpath(posixpath.join(src_dir, "src", key))
                        if sib_src in module_index:
                            candidates.update(module_index[sib_src])
                    src_prefixed = f"src/{key}"
                    if src_prefixed in module_index:
                        candidates.update(module_index[src_prefixed])

                if not candidates:
                    # Peel trailing symbol segments (e.g. `use services::auth::login` -> `services/auth`).
                    for key in probe_keys:
                        if "/" not in key:
                            continue
                        parts = key.split("/")
                        for length in range(len(parts) - 1, 0, -1):
                            sub = "/".join(parts[:length])
                            if sub in module_index:
                                candidates.update(module_index[sub])
                            if src_dir:
                                sib = posixpath.normpath(posixpath.join(src_dir, sub))
                                if sib in module_index:
                                    candidates.update(module_index[sib])
                                sib_src = posixpath.normpath(posixpath.join(src_dir, "src", sub))
                                if sib_src in module_index:
                                    candidates.update(module_index[sib_src])
                            src_prefixed = f"src/{sub}"
                            if src_prefixed in module_index:
                                candidates.update(module_index[src_prefixed])
                            if candidates:
                                break
                        if candidates:
                            break

                if not candidates:
                    tail = cleaned.split("/")[-1].split("::")[-1].split(".")[-1]
                    if tail in module_index and len(tail) >= 4:
                        candidates.update(module_index[tail])

            for tgt in candidates:
                if tgt != src:
                    targets.add(tgt)
        for tgt in targets:
            fan_in[tgt] += 1
    return fan_in


def _collect_git_churn(
    repo_root: Path,
    max_commits: int,
    git_timeout_s: float,
    tracked_files: set[str],
) -> tuple[bool, int, dict[str, int], dict[str, Counter[str]]]:
    """Run a single fast git log to measure file churn and co-modification."""
    touches: dict[str, int] = defaultdict(int)
    partners: dict[str, Counter[str]] = defaultdict(Counter)
    if max_commits <= 0:
        return False, 0, touches, partners

    git_exe = shutil.which("git") or "git"
    resolved_root = Path(repo_root).expanduser().resolve()
    cmd = [
        git_exe,
        "-C",
        str(resolved_root),
        "log",
        "-n",
        str(max_commits),
        "--name-only",
        "--pretty=format:COMMIT:%H",
    ]
    git_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"}
    }
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(resolved_root),
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=git_timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, 0, touches, partners

    if proc.returncode != 0:
        return False, 0, touches, partners

    commits_analyzed = 0
    current_files: list[str] = []

    def _flush_commit(cfiles: list[str]) -> None:
        unique = [f for f in dict.fromkeys(cfiles) if f in tracked_files]
        for f in unique:
            touches[f] += 1
        if 2 <= len(unique) <= 40:
            for f in unique:
                for other in unique:
                    if other != f:
                        partners[f][other] += 1

    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT:"):
            if current_files:
                _flush_commit(current_files)
                current_files = []
            commits_analyzed += 1
        else:
            current_files.append(line.replace("\\", "/"))

    if current_files:
        _flush_commit(current_files)

    return True, commits_analyzed, touches, partners


def _build_recommendation(
    rel_path: str,
    symbols: list[dict[str, Any]],
    total_lines: int,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    parent = posixpath.dirname(rel_path)
    stem = posixpath.splitext(posixpath.basename(rel_path))[0]
    cells_dir = posixpath.join(parent, f"{stem}_cells") if parent else f"{stem}_cells"

    suggested_cells: list[dict[str, Any]] = []
    if repo_root is not None:
        try:
            from .strangler_planner import plan_strangler_split

            plan = plan_strangler_split(rel_path, repo_path=repo_root, emit_ledger=False)
            cells_dir = str(plan.get("cells_dir") or cells_dir)
            for cell in plan.get("cells") or []:
                suggested_cells.append(
                    {
                        "cell_name": cell["cell_name"],
                        "symbols": list(cell.get("symbols") or []),
                        "est_lines": int(cell.get("est_lines", 0)),
                        "start_line": int(cell.get("start_line", 1)),
                        "end_line": int(cell.get("end_line", 1)),
                    }
                )
        except (OSError, ValueError, FileNotFoundError):
            suggested_cells = []

    if not suggested_cells:
        if symbols:
            chunk_size = max(1, math.ceil(len(symbols) / MAX_CELLS))
            for idx in range(0, len(symbols), chunk_size):
                chunk = symbols[idx : idx + chunk_size]
                cell_idx = (idx // chunk_size) + 1
                first_name = chunk[0]["name"].lower().lstrip("_") or f"group{cell_idx}"
                cell_name = f"{first_name}_cell"
                est_lines = sum(max(1, s["end_line"] - s["start_line"] + 1) for s in chunk)
                suggested_cells.append(
                    {
                        "cell_name": cell_name,
                        "symbols": [s["name"] for s in chunk],
                        "est_lines": est_lines,
                    }
                )
        else:
            suggested_cells.append(
                {
                    "cell_name": "core_cell",
                    "symbols": [],
                    "est_lines": total_lines,
                }
            )

    return {
        "strategy": "strangler_fig_cells",
        "facade_path": rel_path,
        "cells_dir": cells_dir,
        "suggested_cells": suggested_cells[:MAX_CELLS],
        "command": f"fractalpus architect plan {rel_path}",
    }


def _compute_contention_score(
    *,
    lines: int,
    definition_count: int,
    import_fan_in: int,
    is_dispatch_hub: bool,
    commit_touches: int,
    co_mod_density: float,
    max_lines: int,
    max_defs: int,
    max_fan_in: int,
    max_touches: int,
) -> float:
    norm_loc = min(1.0, lines / max(1, max_lines)) if max_lines > 0 else 0.0
    norm_defs = min(1.0, definition_count / max(1, max_defs)) if max_defs > 0 else 0.0
    norm_fan_in = min(1.0, import_fan_in / max(1, max_fan_in)) if max_fan_in > 0 else 0.0
    norm_churn = min(1.0, commit_touches / max(1, max_touches)) if max_touches > 0 else 0.0
    norm_comod = min(1.0, co_mod_density / 10.0)
    hub_bonus = 1.0 if is_dispatch_hub else 0.0

    # Absolute size damping so tiny repos don't artificially hit 100.
    size_scale = min(1.0, lines / 400.0)

    raw = (
        28.0 * norm_loc * size_scale
        + 16.0 * norm_defs * size_scale
        + 22.0 * norm_fan_in
        + 14.0 * hub_bonus
        + 12.0 * norm_churn
        + 8.0 * norm_comod
    )
    return round(min(100.0, max(0.0, raw)), 2)


def scan_contention(
    repo_path: str | os.PathLike[str] = ".",
    *,
    top_n: int = 10,
    max_commits: int = 200,
    git_timeout_s: float = 2.5,
    exclude_tests: bool = True,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Scan a repository for Amdahl contention locks and return a structured report."""
    started = time.perf_counter()
    root = Path(repo_path).resolve()

    godot_roots: list[str] = []
    source_files = _walk_source_files(root, exclude_tests=exclude_tests, godot_roots=godot_roots)
    if not source_files:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        if emit_ledger:
            _emit_architect_decision_effect(
                action="scan_contention",
                consumer_id="fractalpus.architect.wave_compiler",
                activation_mechanism="fractalpus.architect.contention_radar:scan_contention",
                before="unscanned_repo",
                after="contention_scanned:files=0,parallelism=100,band=high",
                receipt_id=f"contention_radar:{root.name}:files=0",
                effective=True,
                ops_dir=root / ".ops",
                detail={
                    "files_scanned": 0,
                    "parallelism_score": 100,
                    "parallelism_band": "high",
                    "top_locks_count": 0,
                },
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": str(root),
            "elapsed_ms": elapsed_ms,
            "git_available": False,
            "commits_analyzed": 0,
            "files_scanned": 0,
            "languages": {},
            "swarm_parallelism_score": 100,
            "parallelism_band": "high",
            "amdahl_serial_fraction_est": 0.0,
            "top_locks": [],
            "summary": "No source files found; repository is trivially parallelizable (100/100, high).",
        }

    lang_counts: Counter[str] = Counter()
    records: list[dict[str, Any]] = []
    files_imports: dict[str, set[str]] = {}
    full_symbols_by_path: dict[str, list[dict[str, Any]]] = {}
    rel_paths: list[str] = []
    gd_class_to_file: dict[str, set[str]] = defaultdict(set)
    blood_symbol_to_files: dict[str, set[str]] = defaultdict(set)

    for rel_posix, abs_path, lang in source_files:
        lang_counts[lang] += 1
        rel_paths.append(rel_posix)
        text = _read_text_capped(abs_path)
        lines = text.splitlines()
        total_lines = len(lines)
        code_lines = _count_code_lines(lines, lang)

        if lang == "python":
            symbols, def_count, imports, is_hub = _analyze_python(text, lines)
        elif lang in ("typescript", "javascript"):
            symbols, def_count, imports, is_hub = _analyze_js_ts(lines)
        elif lang == "rust":
            symbols, def_count, imports, is_hub = _analyze_rust(lines)
        elif lang == "gdscript":
            symbols, def_count, imports, is_hub = _analyze_gdscript(
                lines, is_scene=rel_posix.lower().endswith(".tscn")
            )
            for sym in symbols:
                if sym["kind"] == "class_name":
                    gd_class_to_file[sym["name"]].add(rel_posix)
        elif lang == "blood":
            symbols, def_count, imports, is_hub = _analyze_blood(lines)
            for sym in symbols:
                if sym["kind"] in ("service", "effect", "handler", "layer", "namespace"):
                    name = sym["name"]
                    blood_symbol_to_files[name].add(rel_posix)
                    if sym["kind"] == "namespace" and "." in name:
                        blood_symbol_to_files[name.replace(".", "/")].add(rel_posix)
        else:
            symbols, def_count, imports, is_hub = _analyze_go(lines)

        files_imports[rel_posix] = imports
        full_symbols_by_path[rel_posix] = symbols
        records.append(
            {
                "path": rel_posix,
                "language": lang,
                "lines": total_lines,
                "code_lines": code_lines,
                "definition_count": def_count,
                "import_fan_in": 0,
                "import_fan_out": len(imports),
                "is_dispatch_hub": is_hub,
                "commit_touches": 0,
                "co_mod_density": 0.0,
                "co_mod_partners": [],
                "contention_score": 0.0,
                "symbols": symbols[:MAX_SYMBOLS_PER_FILE],
                "recommendation": {},
            }
        )

    rel_paths_set = set(rel_paths)
    module_index = _build_module_index(
        rel_paths,
        gd_class_to_file=gd_class_to_file,
        blood_symbol_to_files=blood_symbol_to_files,
        godot_roots=godot_roots,
    )
    fan_in_map = _resolve_fan_in(
        files_imports,
        module_index,
        godot_roots=godot_roots,
        rel_paths_set=rel_paths_set,
    )
    git_available, commits_analyzed, touches_map, partners_map = _collect_git_churn(
        root, max_commits, git_timeout_s, rel_paths_set
    )

    for rec in records:
        path = rec["path"]
        rec["import_fan_in"] = fan_in_map.get(path, 0)
        touches = touches_map.get(path, 0)
        rec["commit_touches"] = touches
        partner_counter = partners_map.get(path)
        if partner_counter and touches > 0:
            rec["co_mod_density"] = round(sum(partner_counter.values()) / float(touches), 2)
            rec["co_mod_partners"] = [
                {"path": p, "shared_commits": c}
                for p, c in partner_counter.most_common(MAX_CO_MOD_PARTNERS)
            ]

    native_scored: dict[str, Any] | None = None
    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") != "1":
        try:
            from fractalpus.architect.ast_conflict_cones import (
                _invoke_conflict_cone_s0,
            )

            native_records = [
                {
                    "path": r["path"],
                    "lines": r["lines"],
                    "definition_count": r["definition_count"],
                    "import_fan_in": r["import_fan_in"],
                    "is_dispatch_hub": bool(r["is_dispatch_hub"]),
                    "commit_touches": r["commit_touches"],
                    "co_mod_density": float(r["co_mod_density"]),
                }
                for r in records
            ]
            native_scored = _invoke_conflict_cone_s0(
                {
                    "op": "score_contention",
                    "records": native_records,
                    "top_n": max(0, top_n),
                },
                repo_root=root,
            )
        except (ImportError, OSError, RuntimeError, ValueError, TypeError):
            native_scored = None

    if (
        native_scored is not None
        and native_scored.get("ok") is True
        and isinstance(native_scored.get("scores"), list)
        and isinstance(native_scored.get("swarm_parallelism_score"), (int, float))
    ):
        score_by_path = {
            item["path"]: float(item["contention_score"])
            for item in native_scored["scores"]
            if isinstance(item, dict) and "path" in item and "contention_score" in item
        }
        for rec in records:
            if rec["path"] in score_by_path:
                rec["contention_score"] = round(score_by_path[rec["path"]], 2)
        records.sort(key=lambda r: (r["contention_score"], r["lines"]), reverse=True)
        top_locks = records[: max(0, top_n)]
        for rec in top_locks:
            rec["recommendation"] = _build_recommendation(
                rec["path"],
                full_symbols_by_path.get(rec["path"], rec["symbols"]),
                rec["lines"],
                repo_root=root,
            )
        parallelism_score = int(native_scored["swarm_parallelism_score"])
        band = str(native_scored.get("parallelism_band", "high"))
        amdahl_serial = round(float(native_scored.get("amdahl_serial_fraction_est", 0.0)), 3)
    else:
        max_lines = max((r["lines"] for r in records), default=1)
        max_defs = max((r["definition_count"] for r in records), default=1)
        max_fan_in = max((r["import_fan_in"] for r in records), default=1)
        max_touches = max((r["commit_touches"] for r in records), default=1)

        for rec in records:
            rec["contention_score"] = _compute_contention_score(
                lines=rec["lines"],
                definition_count=rec["definition_count"],
                import_fan_in=rec["import_fan_in"],
                is_dispatch_hub=rec["is_dispatch_hub"],
                commit_touches=rec["commit_touches"],
                co_mod_density=rec["co_mod_density"],
                max_lines=max_lines,
                max_defs=max_defs,
                max_fan_in=max_fan_in,
                max_touches=max_touches,
            )

        records.sort(key=lambda r: (r["contention_score"], r["lines"]), reverse=True)
        top_locks = records[: max(0, top_n)]
        for rec in top_locks:
            rec["recommendation"] = _build_recommendation(
                rec["path"],
                full_symbols_by_path.get(rec["path"], rec["symbols"]),
                rec["lines"],
                repo_root=root,
            )

        if top_locks:
            peak = top_locks[0]["contention_score"]
            mean_top3 = sum(r["contention_score"] for r in top_locks[:3]) / float(len(top_locks[:3]))
            weighted_lock = 0.6 * peak + 0.4 * mean_top3
        else:
            weighted_lock = 0.0

        parallelism_score = int(round(max(0.0, min(100.0, 100.0 - weighted_lock * 0.85))))
        if parallelism_score >= 80:
            band = "high"
        elif parallelism_score >= 55:
            band = "moderate"
        else:
            band = "contended"

        amdahl_serial = round(min(1.0, max(0.0, weighted_lock / 120.0)), 3)
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)

    summary = (
        f"Scanned {len(records)} files in {elapsed_ms} ms "
        f"(git={'yes' if git_available else 'no'}, commits={commits_analyzed}). "
        f"Parallelism: {parallelism_score}/100 ({band}), "
        f"estimated serial fraction: {amdahl_serial}."
    )

    if emit_ledger:
        _emit_architect_decision_effect(
            action="scan_contention",
            consumer_id="fractalpus.architect.wave_compiler",
            activation_mechanism="fractalpus.architect.contention_radar:scan_contention",
            before=f"unscanned_repo:files={len(records)}",
            after=(
                f"contention_scanned:score={parallelism_score},"
                f"band={band},locks={len(top_locks)}"
            ),
            receipt_id=f"contention_radar:{root.name}:files={len(records)}:score={parallelism_score}",
            effective=True,
            ops_dir=root / ".ops",
            detail={
                "files_scanned": len(records),
                "parallelism_score": parallelism_score,
                "parallelism_band": band,
                "top_locks_count": len(top_locks),
                "git_available": git_available,
                "commits_analyzed": commits_analyzed,
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "elapsed_ms": elapsed_ms,
        "git_available": git_available,
        "commits_analyzed": commits_analyzed,
        "files_scanned": len(records),
        "languages": dict(sorted(lang_counts.items())),
        "swarm_parallelism_score": parallelism_score,
        "parallelism_band": band,
        "amdahl_serial_fraction_est": amdahl_serial,
        "top_locks": top_locks,
        "summary": summary,
    }


def format_scan_summary(report: dict[str, Any]) -> str:
    """Format a scan_contention report as concise human-readable text."""
    lines = [
        f"Contention Radar — {report.get('repo_root', '.')}",
        f"Parallelism: {report.get('swarm_parallelism_score', 100)}/100 "
        f"({report.get('parallelism_band', 'high')}) | "
        f"Serial est: {report.get('amdahl_serial_fraction_est', 0.0)} | "
        f"Files: {report.get('files_scanned', 0)} | "
        f"Time: {report.get('elapsed_ms', 0.0)} ms",
    ]
    top_locks = report.get("top_locks") or []
    if not top_locks:
        lines.append("No contention locks detected.")
        return "\n".join(lines)

    lines.append("Top contention locks:")
    for idx, lock in enumerate(top_locks, start=1):
        rec = lock.get("recommendation") or {}
        cmd = rec.get("command", "")
        hub_tag = " [HUB]" if lock.get("is_dispatch_hub") else ""
        lines.append(
            f"  {idx}. {lock['path']} ({lock['language']}, {lock['lines']} LOC, "
            f"fan_in={lock['import_fan_in']}, churn={lock['commit_touches']}, "
            f"score={lock['contention_score']}){hub_tag}"
        )
        if cmd:
            lines.append(f"     -> {cmd}")
    return "\n".join(lines)


__all__ = ["scan_contention", "format_scan_summary"]


def _emit_architect_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if detail and detail.get("dry_run"):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.architect.contention_radar"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"architect:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None
