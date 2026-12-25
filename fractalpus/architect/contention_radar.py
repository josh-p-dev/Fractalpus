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
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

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
}

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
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

_DISPATCH_NAME_RE = re.compile(
    r"\b(?:dispatch|router|routes|handlers|commands|registry|subcommands)\b",
    re.IGNORECASE,
)
_SWITCH_OR_ELIF_RE = re.compile(r"^\s*(?:elif\s+|case\s+[^:\n]+:|switch\s+)")


def _is_test_file(filename: str) -> bool:
    lower = filename.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in TEST_FILE_PATTERNS)


def _walk_source_files(root: Path, exclude_tests: bool) -> list[tuple[str, Path, str]]:
    """Return list of (posix_rel_path, abs_path, language)."""
    results: list[tuple[str, Path, str]] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIRS and (not exclude_tests or d not in TEST_DIRS)
        ]
        for fname in filenames:
            if exclude_tests and _is_test_file(fname):
                continue
            ext = os.path.splitext(fname)[1].lower()
            lang = EXT_TO_LANG.get(ext)
            if lang is None:
                continue
            abs_path = Path(dirpath) / fname
            rel_posix = abs_path.relative_to(root).as_posix()
            results.append((rel_posix, abs_path, lang))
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
    comment_prefix = "#" if lang == "python" else "//"
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(comment_prefix):
            continue
        count += 1
    return count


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


def _build_module_index(rel_paths: list[str]) -> dict[str, set[str]]:
    """Map lightweight import tokens (stems / dotted names) to candidate rel paths."""
    index: dict[str, set[str]] = defaultdict(set)
    for rel in rel_paths:
        base = posixpath.basename(rel)
        stem, _ = posixpath.splitext(base)
        no_ext = posixpath.splitext(rel)[0]
        dotted = no_ext.replace("/", ".")
        index[dotted].add(rel)
        index[no_ext].add(rel)
        if stem == "__init__":
            pkg = posixpath.dirname(rel)
            if pkg:
                index[pkg.replace("/", ".")].add(rel)
                index[pkg].add(rel)
                index[posixpath.basename(pkg)].add(rel)
        elif len(stem) >= 4:
            index[stem].add(rel)
    return index


def _resolve_fan_in(
    files_imports: dict[str, set[str]],
    module_index: dict[str, set[str]],
) -> dict[str, int]:
    fan_in: dict[str, int] = defaultdict(int)
    for src, raw_imports in files_imports.items():
        targets: set[str] = set()
        for imp in raw_imports:
            cleaned = imp.strip().lstrip("./").replace("\\", "/")
            if cleaned.startswith("crate::"):
                cleaned = cleaned[len("crate::") :]
            candidates: set[str] = set()
            if cleaned in module_index:
                candidates.update(module_index[cleaned])
            else:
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

    cmd = [
        "git",
        "-C",
        str(repo_root),
        "log",
        "-n",
        str(max_commits),
        "--name-only",
        "--pretty=format:COMMIT:%H",
    ]
    try:
        proc = subprocess.run(
            cmd,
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

            plan = plan_strangler_split(rel_path, repo_path=repo_root)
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
) -> dict[str, Any]:
    """Scan a repository for Amdahl contention locks and return a structured report."""
    started = time.perf_counter()
    root = Path(repo_path).resolve()

    source_files = _walk_source_files(root, exclude_tests=exclude_tests)
    if not source_files:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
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

    module_index = _build_module_index(rel_paths)
    fan_in_map = _resolve_fan_in(files_imports, module_index)
    git_available, commits_analyzed, touches_map, partners_map = _collect_git_churn(
        root, max_commits, git_timeout_s, set(rel_paths)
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
