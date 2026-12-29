"""Pure-stdlib SQLite FTS5 repository code graph with incremental updates and BM25F search.

Stores index data under ``<repo_root>/.ops/cache/code_graph.db`` by default.
"""

from __future__ import annotations

import argparse
import ast
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Iterable

try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        import importlib.util as _importlib_util

        _se_path = Path(__file__).resolve().parent / "summary_emitter.py"
        if _se_path.is_file():
            _se_spec = _importlib_util.spec_from_file_location("summary_emitter", _se_path)
            if _se_spec and _se_spec.loader:
                _se_mod = _importlib_util.module_from_spec(_se_spec)
                _se_spec.loader.exec_module(_se_mod)
                emit_summary = _se_mod.emit_summary
            else:
                def emit_summary(data: dict[str, int]) -> None:  # type: ignore[misc]
                    print(json.dumps(data))
        else:
            def emit_summary(data: dict[str, int]) -> None:  # type: ignore[misc]
                print(json.dumps(data))

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".worktrees",
        "workspaces",
        "build",
        "dist",
        "target",
        "out",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        "site-packages",
        "vendor",
        "third_party",
        ".next",
        ".nuxt",
        ".cargo",
        "htmlcov",
        "coverage",
    }
)

DEFAULT_CODE_GRAPH_MAX_MB = 128.0
CODE_GRAPH_MAX_MB_ENV = "FRACTALPUS_CODE_GRAPH_MAX_MB"
_BYTES_PER_MB = 1024 * 1024


def get_code_graph_max_bytes(max_mb: float | None = None) -> int:
    """Return the hard byte cap for ``code_graph.db`` (default 128 MiB)."""
    if max_mb is not None:
        try:
            val = float(max_mb)
            if math.isfinite(val) and val > 0.0:
                return max(1, int(val * _BYTES_PER_MB))
        except (TypeError, ValueError):
            pass
    raw = os.environ.get(CODE_GRAPH_MAX_MB_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0.0:
                return max(1, int(val * _BYTES_PER_MB))
        except ValueError:
            pass
    return int(DEFAULT_CODE_GRAPH_MAX_MB * _BYTES_PER_MB)


def db_total_size_bytes(db_path: Path | str) -> int:
    """Return combined byte size of a SQLite DB and its ``-wal``/``-shm`` sidecars."""
    base = Path(db_path)
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{base}{suffix}") if suffix else base
        try:
            if candidate.is_file():
                total += candidate.stat().st_size
        except OSError:
            continue
    return total


def _remove_db_and_sidecars(db_path: Path) -> None:
    """Safely remove a SQLite DB and its ``-wal``/``-shm`` sidecars (main DB first)."""
    if db_path.exists():
        try:
            db_path.unlink()
        except OSError:
            return
    for suffix in ("-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            pass


@dataclass(frozen=True)
class _GitignoreRule:
    regex: re.Pattern[str]
    negated: bool
    dir_only: bool


def _gitignore_glob_to_regex(pattern: str) -> str:
    """Convert a single gitignore glob segment (without leading/trailing ``/``) to regex."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern[i:] == "/**":
            out.append("/.*")
            i = n
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape("["))
                i += 1
            else:
                body = pattern[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                elif body.startswith("^"):
                    body = "\\" + body
                out.append(f"[{body}]")
                i = end + 1
        elif pattern[i] == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


def _strip_unescaped_trailing_ws(line: str) -> str:
    """Strip unescaped trailing spaces/tabs per gitignore rules."""
    end = len(line)
    while end > 0 and line[end - 1] in (" ", "\t"):
        bs_count = 0
        j = end - 2
        while j >= 0 and line[j] == "\\":
            bs_count += 1
            j -= 1
        if bs_count % 2 == 1:
            break
        end -= 1
    return line[:end]


class _GitignoreMatcher:
    """Pure-stdlib matcher for root ``.gitignore`` directory and glob patterns."""

    def __init__(self, rules: tuple[_GitignoreRule, ...] = ()) -> None:
        self._rules = rules

    def __bool__(self) -> bool:
        return bool(self._rules)

    @classmethod
    def from_text(cls, text: str) -> "_GitignoreMatcher":
        rules: list[_GitignoreRule] = []
        for raw_line in text.splitlines():
            line = _strip_unescaped_trailing_ws(raw_line.rstrip("\r\n"))
            if not line:
                continue
            if line.startswith("#"):
                continue
            negated = False
            if line.startswith("!"):
                negated = True
                line = line[1:]
            elif line.startswith(r"\#") or line.startswith(r"\!"):
                line = line[1:]
            if not line:
                continue
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
            if not line:
                continue
            anchored = line.startswith("/") or ("/" in line)
            if line.startswith("/"):
                line = line.lstrip("/")
            if not line:
                continue
            body_re = _gitignore_glob_to_regex(line)
            prefix = "^" if anchored else "(?:^|/)"
            try:
                compiled = re.compile(f"{prefix}{body_re}$")
            except re.error:
                continue
            rules.append(_GitignoreRule(regex=compiled, negated=negated, dir_only=dir_only))
        return cls(tuple(rules))

    def is_ignored(self, rel_posix: str, *, is_dir: bool = False) -> bool:
        """Return True if ``rel_posix`` (relative to repo root) is ignored."""
        if not self._rules:
            return False
        norm = rel_posix.replace("\\", "/").strip("/")
        if not norm:
            return False
        ignored = False
        for rule in self._rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.regex.search(norm):
                ignored = not rule.negated
        return ignored

    def is_ignored_path(self, rel_posix: str, *, is_dir: bool = False) -> bool:
        """Return True if ``rel_posix`` or any ancestor directory is ignored."""
        if not self._rules:
            return False
        norm = rel_posix.replace("\\", "/").strip("/")
        if not norm:
            return False
        parts = norm.split("/")
        for idx in range(1, len(parts)):
            ancestor = "/".join(parts[:idx])
            if self.is_ignored(ancestor, is_dir=True):
                return True
        return self.is_ignored(norm, is_dir=is_dir)


def _load_gitignore(repo_root: Path) -> _GitignoreMatcher:
    """Load root ``.gitignore`` from ``repo_root`` (empty matcher if absent)."""
    gitignore_path = repo_root / ".gitignore"
    try:
        if not gitignore_path.is_file():
            return _GitignoreMatcher()
        text = gitignore_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _GitignoreMatcher()
    return _GitignoreMatcher.from_text(text)

DURABILITY_HIGH = "HIGH"
DURABILITY_MEDIUM = "MEDIUM"
DURABILITY_LOW = "LOW"

_HIGH_DURABILITY_FILES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "plugin.json",
        "hooks.json",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "AGENTS.md",
        ".ops/fractalpus.json",
    }
)
_HIGH_DURABILITY_PREFIXES: tuple[str, ...] = (
    "schemas/",
    ".github/workflows/",
    "hooks/",
    "rules/",
)
_MEDIUM_DURABILITY_PREFIXES: tuple[str, ...] = (
    "fractalpus/",
    "scripts/",
)


def _strip_leading_dot_slash(path_str: str) -> str:
    """Normalize backslashes to forward slashes and strip leading ``./`` safely."""
    norm = path_str.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def classify_durability(rel_path: str) -> str:
    """Classify a repository-relative path into Salsa durability tiers (HIGH/MEDIUM/LOW)."""
    norm = _strip_leading_dot_slash(rel_path)
    if norm in _HIGH_DURABILITY_FILES or any(
        norm.startswith(prefix) for prefix in _HIGH_DURABILITY_PREFIXES
    ):
        return DURABILITY_HIGH
    if any(norm.startswith(prefix) for prefix in _MEDIUM_DURABILITY_PREFIXES):
        return DURABILITY_MEDIUM
    return DURABILITY_LOW

_THRESHOLD_KEYWORDS: tuple[str, ...] = (
    "threshold",
    "cutoff",
    "epsilon",
    "margin",
    "min_score",
    "confidence_min",
    "gate",
)
_LIMIT_KEYWORDS: tuple[str, ...] = (
    "limit",
    "max_",
    "min_",
    "cap",
    "budget",
    "timeout",
    "retries",
    "depth",
    "quota",
    "ttl",
)
_CONFIG_KEYWORDS: tuple[str, ...] = (
    "config",
    "cfg",
    "setting",
    "option",
    "default",
    "env",
    "flag",
    "param",
    "schema",
)
_MODEL_KEYWORDS: tuple[str, ...] = (
    "model",
    "llm",
    "tier",
    "embed",
    "token",
    "prompt",
    "weight",
    "bm25",
    "rank",
    "score",
)

_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_DOTTED_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_MAX_SIGNATURE_LEN = 160


@dataclass(frozen=True)
class SearchHit:
    """Single ranked symbol match returned by :meth:`RepoGraph.search_bm25f`."""

    qual_id: str
    bm25_raw: float
    normalized: float
    gap_top2: float
    confidence: float
    rel_path: str = ""
    name: str = ""
    kind: str = ""
    line: int = 0
    clarity: float = 0.0


@dataclass(frozen=True)
class _ParsedSymbol:
    qual_id: str
    rel_path: str
    name: str
    kind: str
    line: int
    end_line: int
    ast_hash: str
    signature: str
    semantic_role: str
    full_signature: str = ""


@dataclass(frozen=True)
class _RawEdge:
    from_qual: str
    to_name: str
    kind: str
    line: int


@dataclass(frozen=True)
class _ParsedFile:
    rel_path: str
    mtime_ns: int
    content_sha256: str
    ast_sha256: str
    symbols: tuple[_ParsedSymbol, ...]
    edges: tuple[_RawEdge, ...]
    import_aliases: dict[str, dict[str, tuple[str, str]]]  # scope_qual -> {local_name: (raw_target, kind)}


def classify_semantic_role(name: str, kind: str = "") -> str:
    """Classify a symbol name into the 5-value semantic role taxonomy."""
    del kind  # reserved for signature compatibility with sibling modules
    lower = name.lower()
    if any(kw in lower for kw in _THRESHOLD_KEYWORDS):
        return "threshold"
    if any(kw in lower for kw in _LIMIT_KEYWORDS):
        return "limit"
    if any(kw in lower for kw in _CONFIG_KEYWORDS):
        return "config"
    if any(kw in lower for kw in _MODEL_KEYWORDS):
        return "model"
    return "internal"


def compute_ast_sha256(node: ast.AST) -> str:
    """Return canonical SHA-256 hex digest of an AST node dump."""
    dumped = ast.dump(node, annotate_fields=True, include_attributes=False)
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def _truncate(text: str, limit: int = _MAX_SIGNATURE_LEN) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 3] + "..."


def _safe_unparse(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _func_full_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = _safe_unparse(node.args)
    sig = f"{prefix} {node.name}({args_str})"
    if node.returns is not None:
        ret_str = _safe_unparse(node.returns)
        if ret_str:
            sig = f"{sig} -> {ret_str}"
    return " ".join(sig.split())


def _func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    return _truncate(_func_full_signature(node))


def _class_full_signature(node: ast.ClassDef) -> str:
    if node.bases:
        bases = ", ".join(_safe_unparse(b) for b in node.bases if _safe_unparse(b))
        if bases:
            return " ".join(f"class {node.name}({bases})".split())
    return " ".join(f"class {node.name}".split())


def _class_signature(node: ast.ClassDef) -> str:
    return _truncate(_class_full_signature(node))


def _assign_full_signature(name: str, value: ast.AST | None, annotation: ast.AST | None) -> str:
    parts = [name]
    if annotation is not None:
        ann = _safe_unparse(annotation)
        if ann:
            parts[0] = f"{name}: {ann}"
    if value is not None:
        val = _safe_unparse(value)
        if val:
            parts.append(f"= {val}")
    return " ".join(" ".join(parts).split())


def _assign_signature(name: str, value: ast.AST | None, annotation: ast.AST | None) -> str:
    return _truncate(_assign_full_signature(name, value, annotation))


def _iter_target_names(target: ast.AST) -> Iterable[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_target_names(elt)


def _callee_dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return ".".join(parts)
    return None


def _collect_import_aliases_in_body(
    nodes: Iterable[ast.AST],
) -> dict[str, tuple[str, str]]:
    """Collect import aliases within a scope in source order without descending into nested defs/classes."""
    aliases: dict[str, tuple[str, str]] = {}
    stack: list[ast.AST] = list(reversed(list(nodes)))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases[local] = (alias.name, "module")
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if node.module:
                    to_name = f"{prefix}.{alias.name}"
                else:
                    to_name = f"{prefix}{alias.name}"
                aliases[local] = (to_name, "symbol_or_module")
        else:
            stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return aliases


def _collect_scoped_import_aliases(
    tree: ast.Module,
    rel_path: str,
) -> dict[str, dict[str, tuple[str, str]]]:
    """Collect import aliases keyed by scope qual_id."""
    scoped: dict[str, dict[str, tuple[str, str]]] = {}
    mod_aliases = _collect_import_aliases_in_body(tree.body)
    if mod_aliases:
        scoped[f"{rel_path}::<module>"] = mod_aliases
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_aliases = _collect_import_aliases_in_body(node.body)
            if fn_aliases:
                scoped[f"{rel_path}::{node.name}"] = fn_aliases
        elif isinstance(node, ast.ClassDef):
            cls_aliases = _collect_import_aliases_in_body(node.body)
            if cls_aliases:
                scoped[f"{rel_path}::{node.name}"] = cls_aliases
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_aliases = _collect_import_aliases_in_body(item.body)
                    if m_aliases:
                        scoped[f"{rel_path}::{node.name}.{item.name}"] = m_aliases
    return scoped


def _collect_calls_in_body(
    nodes: Iterable[ast.AST],
    from_qual: str,
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
) -> None:
    """Walk statements inside a scope without descending into nested defs/classes."""
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            dotted = _callee_dotted_name(node.func)
            if dotted:
                key = (from_qual, dotted, "call", getattr(node, "lineno", 1))
                if key not in seen:
                    seen.add(key)
                    edges_out.append(_RawEdge(*key))
        stack.extend(ast.iter_child_nodes(node))


def _collect_imports_in_body(
    nodes: Iterable[ast.AST],
    from_qual: str,
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
) -> None:
    """Walk statements inside a scope for imports without descending into nested defs/classes."""
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Import):
            lineno = getattr(node, "lineno", 1)
            for alias in node.names:
                key = (from_qual, alias.name, "import", lineno)
                if key not in seen:
                    seen.add(key)
                    edges_out.append(_RawEdge(*key))
        elif isinstance(node, ast.ImportFrom):
            lineno = getattr(node, "lineno", 1)
            prefix = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    to_name = prefix
                elif node.module:
                    to_name = f"{prefix}.{alias.name}"
                else:
                    to_name = f"{prefix}{alias.name}"
                if to_name:
                    key = (from_qual, to_name, "import", lineno)
                    if key not in seen:
                        seen.add(key)
                        edges_out.append(_RawEdge(*key))
        else:
            stack.extend(ast.iter_child_nodes(node))


def _parse_file_parent_depth(
    node: ast.AST,
    parent_depths: dict[str, int],
) -> int | None:
    """Return how many ``.parent`` steps above ``__file__`` ``node`` represents, or None."""
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return 0
        return parent_depths.get(node.id)
    if isinstance(node, ast.Call):
        callee = _callee_dotted_name(node.func)
        if callee in ("Path", "pathlib.Path") and len(node.args) == 1 and not node.keywords:
            return _parse_file_parent_depth(node.args[0], parent_depths)
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("resolve", "absolute")
            and not node.args
        ):
            return _parse_file_parent_depth(node.func.value, parent_depths)
        return None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        inner = _parse_file_parent_depth(node.value, parent_depths)
        return inner + 1 if inner is not None else None
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
        and not isinstance(node.slice.value, bool)
        and node.slice.value >= 0
    ):
        inner = _parse_file_parent_depth(node.value.value, parent_depths)
        return inner + 1 + node.slice.value if inner is not None else None
    return None


def _resolve_relative_from_depth(
    from_rel: str,
    depth: int,
    segments: list[str],
) -> str | None:
    """Join ``segments`` onto the directory ``depth`` parents above ``from_rel``."""
    from_parts = from_rel.split("/")
    if depth <= 0 or depth > len(from_parts):
        return None
    base = list(from_parts[: len(from_parts) - depth])
    for seg in segments:
        norm_seg = seg.replace("\\", "/")
        for part in norm_seg.split("/"):
            if not part or part == ".":
                continue
            if part == "..":
                if not base:
                    return None
                base.pop()
            else:
                base.append(part)
    if not base:
        return None
    return "/".join(base)


def _extract_div_chain(node: ast.AST) -> list[ast.AST]:
    """Flatten left-associative ``BinOp(Div)`` expressions into operand list."""
    parts: list[ast.AST] = []
    cur: ast.AST = node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        parts.append(cur.right)
        cur = cur.left
    parts.append(cur)
    parts.reverse()
    return parts


def _extract_str_segment(
    node: ast.AST,
    path_bindings: dict[str, str],
) -> str | None:
    """Extract a static string path segment from a literal, ``str(...)``, or bound name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in path_bindings:
        return path_bindings[node.id]
    if (
        isinstance(node, ast.Call)
        and _callee_dotted_name(node.func) == "str"
        and len(node.args) == 1
        and not node.keywords
    ):
        return _extract_str_segment(node.args[0], path_bindings)
    return None


def _extract_py_path_from_expr(
    node: ast.AST,
    from_rel: str,
    path_bindings: dict[str, str],
    parent_depths: dict[str, int],
) -> str | None:
    """Statically resolve a ``.py`` path expression for dynamic loader edge extraction."""
    if isinstance(node, ast.Name):
        return path_bindings.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        norm = _strip_leading_dot_slash(node.value)
        if norm.endswith(".py"):
            return norm
        return None
    if isinstance(node, ast.Call):
        callee = _callee_dotted_name(node.func)
        if callee in ("Path", "pathlib.Path", "str") and len(node.args) == 1 and not node.keywords:
            return _extract_py_path_from_expr(
                node.args[0], from_rel, path_bindings, parent_depths
            )
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("resolve", "absolute")
            and not node.args
        ):
            return _extract_py_path_from_expr(
                node.func.value, from_rel, path_bindings, parent_depths
            )
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        chain = _extract_div_chain(node)
        base = chain[0]
        rest = chain[1:]
        literal_segs: list[str] = []
        for seg_node in rest:
            seg = _extract_str_segment(seg_node, path_bindings)
            if seg is None:
                return None
            literal_segs.append(seg)
        depth = _parse_file_parent_depth(base, parent_depths)
        if depth is not None:
            resolved = _resolve_relative_from_depth(from_rel, depth, literal_segs)
            if resolved and resolved.endswith(".py"):
                return resolved
            return None
        base_str = _extract_str_segment(base, path_bindings)
        if base_str is not None:
            joined = _strip_leading_dot_slash(
                "/".join([base_str.strip("/"), *(s.strip("/") for s in literal_segs if s.strip("/"))])
            )
            return joined if joined.endswith(".py") else None
        # Arbitrary root variable (e.g. REPO_ROOT / "scripts" / "ci_router.py")
        joined = _strip_leading_dot_slash(
            "/".join(s.strip("/") for s in literal_segs if s.strip("/"))
        )
        return joined if joined.endswith(".py") else None
    return None


def _get_call_arg(
    call: ast.Call,
    index: int,
    *kw_names: str,
) -> ast.AST | None:
    if len(call.args) > index:
        return call.args[index]
    for kw in call.keywords:
        if kw.arg in kw_names:
            return kw.value
    return None


def _record_dynamic_loader_call(
    call: ast.Call,
    from_qual: str,
    from_rel: str,
    path_bindings: dict[str, str],
    parent_depths: dict[str, int],
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
) -> None:
    dotted = _callee_dotted_name(call.func)
    if not dotted:
        return
    lineno = getattr(call, "lineno", 1)

    if dotted == "spec_from_file_location" or dotted.endswith(".spec_from_file_location"):
        name_arg = _get_call_arg(call, 0, "name")
        path_arg = _get_call_arg(call, 1, "location")
        resolved_path = (
            _extract_py_path_from_expr(path_arg, from_rel, path_bindings, parent_depths)
            if path_arg is not None
            else None
        )
        if resolved_path is not None:
            key = (from_qual, resolved_path, "import", lineno)
            if key not in seen:
                seen.add(key)
                edges_out.append(_RawEdge(*key))
            return
        if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
            name_str = name_arg.value.strip()
            if _DOTTED_NAME_RE.fullmatch(name_str):
                key = (from_qual, name_str, "import", lineno)
                if key not in seen:
                    seen.add(key)
                    edges_out.append(_RawEdge(*key))
        return

    if dotted == "load_sibling_module" or dotted.endswith(".load_sibling_module"):
        mod_arg = _get_call_arg(call, 0, "module_name", "name")
        if isinstance(mod_arg, ast.Constant) and isinstance(mod_arg.value, str):
            mod_name = mod_arg.value.strip()
            if mod_name.endswith(".py"):
                mod_name = mod_name[:-3]
            if _DOTTED_NAME_RE.fullmatch(mod_name):
                for target in (f".{mod_name}", mod_name):
                    key = (from_qual, target, "import", lineno)
                    if key not in seen:
                        seen.add(key)
                        edges_out.append(_RawEdge(*key))


def _collect_scope_data_in_body(
    nodes: Iterable[ast.AST],
    from_qual: str,
    from_rel: str,
    edges_out: list[_RawEdge],
    seen: set[tuple[str, str, str, int]],
    base_path_bindings: dict[str, str] | None = None,
    base_parent_depths: dict[str, int] | None = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, str], dict[str, int]]:
    """Single-pass scope walker collecting imports, aliases, calls, and dynamic loader edges."""
    aliases: dict[str, tuple[str, str]] = {}
    path_bindings = dict(base_path_bindings) if base_path_bindings else {}
    parent_depths = dict(base_parent_depths) if base_parent_depths else {}
    stack: list[ast.AST] = list(reversed(list(nodes)))
    append_edge = edges_out.append
    seen_add = seen.add
    iter_children = ast.iter_child_nodes

    while stack:
        node = stack.pop()
        ntype = type(node)
        if ntype is ast.FunctionDef or ntype is ast.AsyncFunctionDef or ntype is ast.ClassDef:
            continue
        if ntype is ast.Import:
            lineno = getattr(node, "lineno", 1)
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases[local] = (alias.name, "module")
                key = (from_qual, alias.name, "import", lineno)
                if key not in seen:
                    seen_add(key)
                    append_edge(_RawEdge(*key))
            continue
        if ntype is ast.ImportFrom:
            lineno = getattr(node, "lineno", 1)
            prefix = "." * node.level + (node.module or "")
            mod = node.module
            for alias in node.names:
                aname = alias.name
                if aname == "*":
                    to_name = prefix
                else:
                    local = alias.asname or aname
                    if mod:
                        to_name = f"{prefix}.{aname}"
                    else:
                        to_name = f"{prefix}{aname}"
                    aliases[local] = (to_name, "symbol_or_module")
                if to_name:
                    key = (from_qual, to_name, "import", lineno)
                    if key not in seen:
                        seen_add(key)
                        append_edge(_RawEdge(*key))
            continue
        if ntype is ast.Call:
            dotted = _callee_dotted_name(node.func)
            if dotted:
                key = (from_qual, dotted, "call", getattr(node, "lineno", 1))
                if key not in seen:
                    seen_add(key)
                    append_edge(_RawEdge(*key))
                if (
                    dotted == "spec_from_file_location"
                    or dotted.endswith(".spec_from_file_location")
                    or dotted == "load_sibling_module"
                    or dotted.endswith(".load_sibling_module")
                ):
                    _record_dynamic_loader_call(
                        node, from_qual, from_rel, path_bindings, parent_depths, edges_out, seen
                    )
        elif ntype is ast.Assign and node.value is not None:
            resolved_path = _extract_py_path_from_expr(
                node.value, from_rel, path_bindings, parent_depths
            )
            depth = _parse_file_parent_depth(node.value, parent_depths)
            if resolved_path is not None or depth is not None:
                for target in node.targets:
                    if type(target) is ast.Name:
                        if resolved_path is not None:
                            path_bindings[target.id] = resolved_path
                        if depth is not None:
                            parent_depths[target.id] = depth
        elif ntype is ast.AnnAssign and node.value is not None:
            if type(node.target) is ast.Name:
                resolved_path = _extract_py_path_from_expr(
                    node.value, from_rel, path_bindings, parent_depths
                )
                depth = _parse_file_parent_depth(node.value, parent_depths)
                if resolved_path is not None:
                    path_bindings[node.target.id] = resolved_path
                if depth is not None:
                    parent_depths[node.target.id] = depth

        children = list(iter_children(node))
        if children:
            children.reverse()
            stack.extend(children)

    return aliases, path_bindings, parent_depths


def _parse_python_file_with_error(
    full_path: Path,
    rel_path: str,
    *,
    raw_bytes: bytes | None = None,
    mtime_ns: int | None = None,
) -> tuple[_ParsedFile | None, str | None]:
    """Parse a Python source file into symbols, raw edges, and metadata, returning any error."""
    try:
        if mtime_ns is None:
            mtime_ns = full_path.stat().st_mtime_ns
        if raw_bytes is None:
            raw_bytes = full_path.read_bytes()
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return None, f"{type(exc).__name__}: {exc}"

    content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    ast_sha256 = compute_ast_sha256(tree)
    module_qual = f"{rel_path}::<module>"

    symbols: list[_ParsedSymbol] = []
    edges: list[_RawEdge] = []
    seen_edges: set[tuple[str, str, str, int]] = set()
    seen_symbols: set[str] = set()

    def add_symbol(
        qual_id: str,
        name: str,
        kind: str,
        node: ast.AST,
        signature: str,
        full_signature: str = "",
    ) -> None:
        if qual_id in seen_symbols:
            return
        seen_symbols.add(qual_id)
        line = getattr(node, "lineno", 1)
        end_line = getattr(node, "end_lineno", None) or line
        symbols.append(
            _ParsedSymbol(
                qual_id=qual_id,
                rel_path=rel_path,
                name=name,
                kind=kind,
                line=line,
                end_line=end_line,
                ast_hash=compute_ast_sha256(node),
                signature=signature,
                semantic_role=classify_semantic_role(name, kind),
                full_signature=full_signature or signature,
            )
        )

    import_aliases: dict[str, dict[str, tuple[str, str]]] = {}
    mod_aliases, mod_path_bindings, mod_parent_depths = _collect_scope_data_in_body(
        tree.body, module_qual, rel_path, edges, seen_edges
    )
    if mod_aliases:
        import_aliases[module_qual] = mod_aliases

    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            qual_id = f"{rel_path}::{node.name}"
            full_sig = _func_full_signature(node)
            add_symbol(qual_id, node.name, "function", node, _truncate(full_sig), full_sig)
            fn_aliases, _, _ = _collect_scope_data_in_body(
                node.body, qual_id, rel_path, edges, seen_edges, mod_path_bindings, mod_parent_depths
            )
            if fn_aliases:
                import_aliases[qual_id] = fn_aliases
        elif isinstance(node, ast.AsyncFunctionDef):
            qual_id = f"{rel_path}::{node.name}"
            full_sig = _func_full_signature(node)
            add_symbol(qual_id, node.name, "async_function", node, _truncate(full_sig), full_sig)
            fn_aliases, _, _ = _collect_scope_data_in_body(
                node.body, qual_id, rel_path, edges, seen_edges, mod_path_bindings, mod_parent_depths
            )
            if fn_aliases:
                import_aliases[qual_id] = fn_aliases
        elif isinstance(node, ast.ClassDef):
            cls_qual = f"{rel_path}::{node.name}"
            full_sig = _class_full_signature(node)
            add_symbol(cls_qual, node.name, "class", node, _truncate(full_sig), full_sig)
            cls_aliases, cls_path_bindings, cls_parent_depths = _collect_scope_data_in_body(
                node.body, cls_qual, rel_path, edges, seen_edges, mod_path_bindings, mod_parent_depths
            )
            if cls_aliases:
                import_aliases[cls_qual] = cls_aliases
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    m_qual = f"{rel_path}::{node.name}.{item.name}"
                    m_full_sig = _func_full_signature(item)
                    add_symbol(m_qual, item.name, "method", item, _truncate(m_full_sig), m_full_sig)
                    m_aliases, _, _ = _collect_scope_data_in_body(
                        item.body, m_qual, rel_path, edges, seen_edges, cls_path_bindings, cls_parent_depths
                    )
                    if m_aliases:
                        import_aliases[m_qual] = m_aliases
                elif isinstance(item, ast.AsyncFunctionDef):
                    m_qual = f"{rel_path}::{node.name}.{item.name}"
                    m_full_sig = _func_full_signature(item)
                    add_symbol(m_qual, item.name, "async_method", item, _truncate(m_full_sig), m_full_sig)
                    m_aliases, _, _ = _collect_scope_data_in_body(
                        item.body, m_qual, rel_path, edges, seen_edges, cls_path_bindings, cls_parent_depths
                    )
                    if m_aliases:
                        import_aliases[m_qual] = m_aliases
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _iter_target_names(target):
                    if name.startswith("__") and name.endswith("__"):
                        continue
                    kind = "constant" if _CONST_RE.fullmatch(name) else "variable"
                    qual_id = f"{rel_path}::{name}"
                    full_sig = _assign_full_signature(name, node.value, None)
                    add_symbol(qual_id, name, kind, node, _truncate(full_sig), full_sig)
        elif isinstance(node, ast.AnnAssign):
            for name in _iter_target_names(node.target):
                if name.startswith("__") and name.endswith("__"):
                    continue
                kind = "constant" if _CONST_RE.fullmatch(name) else "variable"
                qual_id = f"{rel_path}::{name}"
                full_sig = _assign_full_signature(name, node.value, node.annotation)
                add_symbol(
                    qual_id,
                    name,
                    kind,
                    node,
                    _truncate(full_sig),
                    full_sig,
                )

    edges.sort(key=lambda e: (e.from_qual, e.kind, e.line, e.to_name))

    return (
        _ParsedFile(
            rel_path=rel_path,
            mtime_ns=mtime_ns,
            content_sha256=content_sha256,
            ast_sha256=ast_sha256,
            symbols=tuple(symbols),
            edges=tuple(edges),
            import_aliases=import_aliases,
        ),
        None,
    )


def _parse_python_file(
    full_path: Path,
    rel_path: str,
    *,
    raw_bytes: bytes | None = None,
    mtime_ns: int | None = None,
) -> _ParsedFile | None:
    """Parse a Python source file into symbols, raw edges, and metadata."""
    parsed, _err = _parse_python_file_with_error(
        full_path, rel_path, raw_bytes=raw_bytes, mtime_ns=mtime_ns
    )
    return parsed


def _read_import_aliases_from_disk(
    full_path: Path, rel_path: str
) -> dict[str, dict[str, tuple[str, str]]]:
    """Lightweight AST read to recover scoped import aliases for call re-resolution."""
    try:
        source = full_path.read_bytes().decode("utf-8")
        tree = ast.parse(source, filename=str(full_path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return {}
    return _collect_scoped_import_aliases(tree, rel_path)


def _is_test_file(rel: str) -> bool:
    """Return True iff ``rel`` is a repo pytest module under ``tests/`` (excluding fixtures)."""
    return (
        rel.startswith("tests/")
        and rel.endswith(".py")
        and not rel.startswith("tests/fixtures/")
        and (
            rel.rsplit("/", 1)[-1].startswith("test_")
            or rel.rsplit("/", 1)[-1].endswith("_test.py")
        )
    )


def _test_tree_references_targets(
    tree: ast.Module,
    rel: str,
    target_files: set[str],
    file_set: set[str],
    symbols_by_file: dict[str, dict[str, str]],
    unique_changed_symbols: dict[str, str],
) -> bool:
    """Return True iff any import/call/dynamic-loader edge in ``tree`` resolves to ``target_files``."""
    edges: list[_RawEdge] = []
    seen_edges: set[tuple[str, str, str, int]] = set()
    scoped_aliases: dict[str, dict[str, tuple[str, str]]] = {}
    test_defs: set[str] = set()
    module_qual = f"{rel}::<module>"

    mod_aliases, mod_path_bindings, mod_parent_depths = _collect_scope_data_in_body(
        tree.body, module_qual, rel, edges, seen_edges
    )
    if mod_aliases:
        scoped_aliases[module_qual] = mod_aliases

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            test_defs.add(node.name)
            qual_id = f"{rel}::{node.name}"
            fn_aliases, _, _ = _collect_scope_data_in_body(
                node.body,
                qual_id,
                rel,
                edges,
                seen_edges,
                mod_path_bindings,
                mod_parent_depths,
            )
            if fn_aliases:
                scoped_aliases[qual_id] = fn_aliases
        elif isinstance(node, ast.ClassDef):
            test_defs.add(node.name)
            cls_qual = f"{rel}::{node.name}"
            cls_aliases, cls_path_bindings, cls_parent_depths = _collect_scope_data_in_body(
                node.body,
                cls_qual,
                rel,
                edges,
                seen_edges,
                mod_path_bindings,
                mod_parent_depths,
            )
            if cls_aliases:
                scoped_aliases[cls_qual] = cls_aliases
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_qual = f"{rel}::{node.name}.{item.name}"
                    m_aliases, _, _ = _collect_scope_data_in_body(
                        item.body,
                        m_qual,
                        rel,
                        edges,
                        seen_edges,
                        cls_path_bindings,
                        cls_parent_depths,
                    )
                    if m_aliases:
                        scoped_aliases[m_qual] = m_aliases
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _iter_target_names(target):
                    if not (name.startswith("__") and name.endswith("__")):
                        test_defs.add(name)
        elif isinstance(node, ast.AnnAssign):
            for name in _iter_target_names(node.target):
                if not (name.startswith("__") and name.endswith("__")):
                    test_defs.add(name)

    def _hits_target(resolved: str | None) -> bool:
        return resolved is not None and resolved.split("::", 1)[0] in target_files

    module_aliases = scoped_aliases.get(module_qual, {})
    for edge in edges:
        if edge.kind == "import":
            if _hits_target(
                _resolve_import_target(rel, edge.to_name, file_set, symbols_by_file)
            ):
                return True
            continue

        parts = edge.to_name.split(".")
        first = parts[0]
        local_aliases = (
            scoped_aliases.get(edge.from_qual, {})
            if edge.from_qual != module_qual
            else {}
        )
        aliases = (
            {**module_aliases, **local_aliases} if local_aliases else module_aliases
        )
        alias_entry = aliases.get(first)
        if alias_entry is not None:
            raw_target, _alias_kind = alias_entry
            if len(parts) == 1:
                if _hits_target(
                    _resolve_import_target(rel, raw_target, file_set, symbols_by_file)
                ):
                    return True
            else:
                combined = f"{raw_target}.{'.'.join(parts[1:])}"
                if _hits_target(
                    _resolve_import_target(rel, combined, file_set, symbols_by_file)
                ):
                    return True
                if _hits_target(
                    _resolve_import_target(rel, raw_target, file_set, symbols_by_file)
                ):
                    return True
        elif len(parts) == 1 and first not in test_defs:
            if _hits_target(unique_changed_symbols.get(first)):
                return True

    return False


def _to_posix_rel(
    path: Path | str,
    repo_root: Path,
    *,
    gitignore: _GitignoreMatcher | None = None,
) -> str | None:
    """Normalize a path to POSIX rel_path under repo_root, or None if outside/ignored."""
    raw = Path(path)
    if raw.is_absolute():
        candidate = raw.resolve()
    else:
        candidate = (repo_root / raw).resolve()
    try:
        rel = candidate.relative_to(repo_root)
    except ValueError:
        return None
    parts = rel.parts
    if not parts:
        return None
    if any(part in IGNORED_DIRS for part in parts[:-1]):
        return None
    if parts[-1] in IGNORED_DIRS:
        return None
    rel_posix = "/".join(parts)
    matcher = _load_gitignore(repo_root) if gitignore is None else gitignore
    if matcher and matcher.is_ignored_path(rel_posix, is_dir=candidate.is_dir()):
        return None
    return rel_posix


def _walk_python_files(repo_root: Path) -> list[str]:
    """Return sorted POSIX relative paths for all Python files under repo_root."""
    gitignore = _load_gitignore(repo_root)
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        cur_dir = Path(dirpath)
        try:
            rel_dir = cur_dir.relative_to(repo_root)
            rel_dir_posix = "" if not rel_dir.parts else "/".join(rel_dir.parts)
        except ValueError:
            rel_dir_posix = ""
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in IGNORED_DIRS:
                continue
            child_rel = f"{rel_dir_posix}/{d}" if rel_dir_posix else d
            if gitignore.is_ignored(child_rel, is_dir=True):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            file_rel = f"{rel_dir_posix}/{fname}" if rel_dir_posix else fname
            if gitignore.is_ignored(file_rel, is_dir=False):
                continue
            results.append(file_rel)
    results.sort()
    return results


def _resolve_module_parts(
    from_rel: str,
    level: int,
    parts: list[str],
    file_set: set[str],
) -> str | None:
    """Resolve dotted module parts (with optional relative import level) to a rel_path."""
    if level > 0:
        from_parts = from_rel.split("/")
        # Base directory is parent of from_rel; level=1 stays in that directory.
        base_parts = from_parts[:-1]
        up = level - 1
        if up > len(base_parts):
            return None
        prefix_parts = base_parts[: len(base_parts) - up] if up > 0 else base_parts
        target_parts = prefix_parts + parts
    else:
        target_parts = parts

    if not target_parts:
        return None

    rel_py = "/".join(target_parts) + ".py"
    if rel_py in file_set:
        return rel_py
    rel_init = "/".join(target_parts) + "/__init__.py"
    if rel_init in file_set:
        return rel_init
    return None


def _resolve_import_target(
    from_rel: str,
    to_name: str,
    file_set: set[str],
    symbols_by_file: dict[str, dict[str, str]],
) -> str | None:
    """Resolve an import target string to a file rel_path or file::symbol qual_id."""
    if not to_name:
        return None
    direct_norm = _strip_leading_dot_slash(to_name)
    if direct_norm in file_set:
        return direct_norm

    stripped = to_name.lstrip(".")
    level = len(to_name) - len(stripped)
    parts = [p for p in stripped.split(".") if p]
    if not parts:
        return None

    # 1. Whole target is a module (e.g. import a.b, from pkg import submod, from . import b)
    mod_rel = _resolve_module_parts(from_rel, level, parts, file_set)
    if mod_rel is not None:
        return mod_rel

    # 2. Target is module.symbol (e.g. from pkg.mod import func, from .mod import Cls)
    if len(parts) >= 2:
        parent_mod = _resolve_module_parts(from_rel, level, parts[:-1], file_set)
        if parent_mod is not None:
            sym_name = parts[-1]
            sym_qual = symbols_by_file.get(parent_mod, {}).get(sym_name)
            if sym_qual is not None:
                return sym_qual
            return parent_mod
    elif level > 0:
        # e.g. from . import sym_name (defined in __init__.py)
        pkg_init = _resolve_module_parts(from_rel, level, [], file_set)
        if pkg_init is not None:
            sym_qual = symbols_by_file.get(pkg_init, {}).get(parts[0])
            if sym_qual is not None:
                return sym_qual

    # 3. Bare-stem fallback for scripts/ and hooks/ modules
    if level == 0 and parts:
        def _resolve_under_prefix(prefix: str) -> str | None:
            prefixed = _resolve_module_parts(from_rel, 0, [prefix, *parts], file_set)
            if prefixed is not None:
                return prefixed
            if len(parts) >= 2:
                parent_mod = _resolve_module_parts(
                    from_rel, 0, [prefix, *parts[:-1]], file_set
                )
                if parent_mod is not None:
                    sym_qual = symbols_by_file.get(parent_mod, {}).get(parts[-1])
                    return sym_qual if sym_qual is not None else parent_mod
            return None

        scripts_target = _resolve_under_prefix("scripts")
        hooks_target = _resolve_under_prefix("hooks")
        if scripts_target is not None and hooks_target is None:
            return scripts_target
        if hooks_target is not None and scripts_target is None:
            return hooks_target
        if scripts_target is not None and hooks_target is not None:
            if from_rel.startswith("hooks/"):
                return hooks_target
            if from_rel.startswith(("scripts/", "tests/")):
                return scripts_target
            return None

    return None


class RepoGraph:
    """SQLite WAL + FTS5 BM25F code graph for Python repositories."""

    def __init__(
        self,
        db_path: Path | str,
        repo_root: Path | str | None = None,
        *,
        max_db_mb: float | None = None,
    ) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.max_db_bytes = get_code_graph_max_bytes(max_db_mb)
        self.was_reset_for_size_cap = False
        if self._is_memory:
            self.db_path = Path(":memory:")
            self.repo_root = (
                Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
            )
            self._conn = sqlite3.connect(":memory:")
        else:
            self.db_path = Path(db_path).resolve()
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if repo_root is None:
                if (
                    self.db_path.parent.name == "cache"
                    and self.db_path.parent.parent.name == ".ops"
                ):
                    self.repo_root = self.db_path.parent.parent.parent.resolve()
                else:
                    self.repo_root = self.db_path.parent.resolve()
            else:
                self.repo_root = Path(repo_root).resolve()
            if self.db_path.exists() or any(
                Path(f"{self.db_path}{s}").exists() for s in ("-wal", "-shm")
            ):
                if db_total_size_bytes(self.db_path) > self.max_db_bytes:
                    _remove_db_and_sidecars(self.db_path)
                    remaining = db_total_size_bytes(self.db_path)
                    if remaining > self.max_db_bytes:
                        raise OSError(
                            f"code_graph DB exceeds size cap ({remaining} > {self.max_db_bytes} bytes) "
                            "and could not be reset"
                        )
                    self.was_reset_for_size_cap = True
            self._conn = sqlite3.connect(str(self.db_path))

        self.last_parse_errors: dict[str, str] = {}
        self.last_stats: dict[str, int] = {
            "backdated_count": 0,
            "semantic_changed_count": 0,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
        }
        try:
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            if not self._is_memory:
                row = self._conn.execute("PRAGMA journal_mode;").fetchone()
                if not row or str(row[0]).lower() != "wal":
                    self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()
        except Exception:
            self.close()
            raise

    def _estimated_db_bytes(self) -> int:
        """Return max of on-disk DB+sidecar bytes and SQLite page_count*page_size."""
        on_disk = 0 if self._is_memory else db_total_size_bytes(self.db_path)
        if self._conn is None:
            return on_disk
        try:
            pc_row = self._conn.execute("PRAGMA page_count;").fetchone()
            ps_row = self._conn.execute("PRAGMA page_size;").fetchone()
            logical = int(pc_row[0]) * int(ps_row[0]) if pc_row and ps_row else 0
        except sqlite3.Error:
            logical = 0
        return max(on_disk, logical)

    def _reset_oversized_db(self) -> None:
        """Close, remove oversized DB + sidecars, and recreate an empty bounded DB."""
        if self._is_memory:
            return
        try:
            if self._conn is not None:
                self._conn.rollback()
        except sqlite3.Error:
            pass
        self.close()
        _remove_db_and_sidecars(self.db_path)
        remaining = db_total_size_bytes(self.db_path)
        if remaining > self.max_db_bytes:
            raise OSError(
                f"code_graph DB exceeds size cap ({remaining} > {self.max_db_bytes} bytes) "
                "and could not be reset"
            )
        self.was_reset_for_size_cap = True
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        if not row or str(row[0]).lower() != "wal":
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error:
            pass

    @classmethod
    def for_repo(cls, repo_root: Path | str, *, max_db_mb: float | None = None) -> "RepoGraph":
        """Open or create ``<repo_root>/.ops/cache/code_graph.db``."""
        root = Path(repo_root).resolve()
        db_path = root / ".ops" / "cache" / "code_graph.db"
        return cls(db_path=db_path, repo_root=root, max_db_mb=max_db_mb)

    @classmethod
    def open_for_impact(
        cls, repo_root: Path | str, *, persist: bool = True
    ) -> "RepoGraph":
        """Open a graph for impact analysis, avoiding cache pollution when uncached."""
        root = Path(repo_root).resolve()
        if persist and (root / ".ops" / "cache").is_dir():
            graph: RepoGraph | None = None
            try:
                graph = cls.for_repo(root)
                if not graph.is_build_complete():
                    graph.build(root)
                else:
                    disk_files = _walk_python_files(root)
                    disk_set = set(disk_files)
                    db_files = {
                        str(row[0]): int(row[1])
                        for row in graph._conn.execute(
                            "SELECT rel_path, mtime_ns FROM files"
                        ).fetchall()
                    }
                    stale_paths: list[str] = []
                    for rel in disk_files:
                        if rel not in db_files:
                            stale_paths.append(rel)
                        else:
                            try:
                                mtime_ns = (root / rel).stat().st_mtime_ns
                            except OSError:
                                stale_paths.append(rel)
                                continue
                            if mtime_ns != db_files[rel]:
                                stale_paths.append(rel)
                    for rel in db_files:
                        if rel not in disk_set:
                            stale_paths.append(rel)

                    if stale_paths:
                        if len(stale_paths) > 200 or len(stale_paths) > max(
                            20, len(db_files) // 4
                        ):
                            graph.build(root)
                        else:
                            graph.update_incremental(stale_paths, repo_root=root)
                return graph
            except (sqlite3.Error, OSError):
                if graph is not None:
                    try:
                        graph.close()
                    except Exception:
                        pass
                fallback = cls(":memory:", repo_root=root)
                fallback.build(root)
                return fallback

        graph = cls(":memory:", repo_root=root)
        graph.build(root)
        return graph

    @classmethod
    def fast_impact_tests(
        cls,
        repo_root: Path | str,
        changed_paths: Iterable[str | Path],
        *,
        max_depth: int = 1,
    ) -> dict[str, Any]:
        """Compute impacted test files without building a full cold SQLite graph."""
        root = Path(repo_root).resolve()
        gitignore = _load_gitignore(root)

        normalized_changed: list[str] = []
        seen_changed: set[str] = set()
        for raw_path in changed_paths:
            rel = _to_posix_rel(raw_path, root, gitignore=gitignore)
            if rel is None:
                fallback = _strip_leading_dot_slash(str(raw_path))
                if fallback and not gitignore.is_ignored_path(fallback):
                    rel = fallback
            if rel and rel not in seen_changed:
                seen_changed.add(rel)
                normalized_changed.append(rel)

        # Warm DB fast path: reuse existing complete cache DB if within size cap.
        db_path = root / ".ops" / "cache" / "code_graph.db"
        if db_path.is_file() and db_total_size_bytes(db_path) <= get_code_graph_max_bytes():
            try:
                with cls.for_repo(root) as graph:
                    if graph.is_build_complete():
                        return graph.impact_tests(normalized_changed, max_depth=max_depth)
            except (sqlite3.Error, OSError):
                pass

        # Multi-hop fallback without warm DB.
        if max_depth > 1:
            with cls.open_for_impact(root, persist=False) as graph:
                return graph.impact_tests(normalized_changed, max_depth=max_depth)

        # Step 1: Fail-closed parse check on ALL changed .py files.
        parse_errors: dict[str, str] = {}
        non_test_changed_py: set[str] = set()
        symbols_by_file: dict[str, dict[str, str]] = {}
        exported_symbol_files: dict[str, set[str]] = {}
        needles: set[str] = set()

        for rel in normalized_changed:
            if not rel.endswith(".py"):
                continue
            full_path = root / rel
            if not full_path.is_file():
                continue
            try:
                source = full_path.read_bytes().decode("utf-8")
                tree = ast.parse(source, filename=rel)
            except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                parse_errors[rel] = f"{type(exc).__name__}: {exc}"
                continue

            if _is_test_file(rel):
                continue

            non_test_changed_py.add(rel)
            p = Path(rel)
            needles.add(rel)
            needles.add(p.name)
            if p.stem:
                needles.add(p.stem)
            if p.name == "__init__.py":
                if p.parent.name:
                    needles.add(p.parent.name)
                pkg_parts = list(p.parent.parts)
                if pkg_parts:
                    needles.add(".".join(pkg_parts))
            else:
                dotted_parts = list(p.with_suffix("").parts)
                if dotted_parts:
                    needles.add(".".join(dotted_parts))

            file_syms: dict[str, str] = {}
            for node in tree.body:
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    name = node.name
                    file_syms[name] = f"{rel}::{name}"
                    exported_symbol_files.setdefault(name, set()).add(rel)
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        for name in _iter_target_names(target):
                            if name.startswith("__") and name.endswith("__"):
                                continue
                            file_syms[name] = f"{rel}::{name}"
                            exported_symbol_files.setdefault(name, set()).add(rel)
                elif isinstance(node, ast.AnnAssign):
                    for name in _iter_target_names(node.target):
                        if name.startswith("__") and name.endswith("__"):
                            continue
                        file_syms[name] = f"{rel}::{name}"
                        exported_symbol_files.setdefault(name, set()).add(rel)
            if file_syms:
                symbols_by_file[rel] = file_syms

        # Step 2: Test-only / zero-depth immediate short-circuit.
        impacted_files: set[str] = set(normalized_changed)
        impacted_tests: set[str] = {
            p for p in normalized_changed if _is_test_file(p) and (root / p).is_file()
        }
        if max_depth <= 0 or not non_test_changed_py:
            return {
                "impacted_files": sorted(impacted_files),
                "impacted_tests": sorted(impacted_tests),
                "parse_errors": parse_errors,
                "max_depth": int(max_depth),
            }

        # Step 3: Direct 1-hop test scan across tests/ with substring pre-filter.
        file_set: set[str] = set(non_test_changed_py)
        for rel in non_test_changed_py:
            if rel.startswith("scripts/"):
                mirror = "hooks/" + rel[len("scripts/") :]
                if (root / mirror).is_file():
                    file_set.add(mirror)
            elif rel.startswith("hooks/"):
                mirror = "scripts/" + rel[len("hooks/") :]
                if (root / mirror).is_file():
                    file_set.add(mirror)

        unique_changed_symbols: dict[str, str] = {
            name: f"{next(iter(rels))}::{name}"
            for name, rels in exported_symbol_files.items()
            if len(rels) == 1
        }
        needles.discard("")
        needle_tuple = tuple(sorted(needles))

        tests_dir = root / "tests"
        if tests_dir.is_dir() and needle_tuple:
            for dirpath, dirnames, filenames in os.walk(tests_dir):
                cur_dir = Path(dirpath)
                try:
                    rel_dir = cur_dir.relative_to(root)
                    rel_dir_posix = "" if not rel_dir.parts else "/".join(rel_dir.parts)
                except ValueError:
                    rel_dir_posix = ""
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in IGNORED_DIRS
                    and not (d == "fixtures" and cur_dir == tests_dir)
                    and not gitignore.is_ignored(
                        f"{rel_dir_posix}/{d}" if rel_dir_posix else d, is_dir=True
                    )
                )
                for fname in sorted(filenames):
                    if not fname.endswith(".py"):
                        continue
                    if not (fname.startswith("test_") or fname.endswith("_test.py")):
                        continue
                    full_path = cur_dir / fname
                    try:
                        rel = "/".join(full_path.relative_to(root).parts)
                    except ValueError:
                        continue
                    if gitignore.is_ignored(rel, is_dir=False):
                        continue
                    if rel in impacted_tests or not _is_test_file(rel):
                        continue
                    try:
                        source = full_path.read_bytes().decode("utf-8")
                    except (UnicodeDecodeError, OSError) as exc:
                        parse_errors[rel] = f"{type(exc).__name__}: {exc}"
                        continue
                    if not any(needle in source for needle in needle_tuple):
                        continue
                    try:
                        tree = ast.parse(source, filename=rel)
                    except SyntaxError as exc:
                        parse_errors[rel] = f"{type(exc).__name__}: {exc}"
                        continue
                    if _test_tree_references_targets(
                        tree,
                        rel,
                        non_test_changed_py,
                        file_set,
                        symbols_by_file,
                        unique_changed_symbols,
                    ):
                        impacted_tests.add(rel)
                        impacted_files.add(rel)

        return {
            "impacted_files": sorted(impacted_files),
            "impacted_tests": sorted(impacted_tests),
            "parse_errors": parse_errors,
            "max_depth": int(max_depth),
        }

    def _init_schema(self) -> None:
        existing_objs = {
            row[0]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
            ).fetchall()
        }
        required_tables = {
            "files",
            "symbols",
            "symbol_signatures",
            "graph_meta",
            "edges",
            "symbols_fts",
        }
        required_indexes = {
            "idx_edges_resolved_to_qual",
            "idx_edges_from_qual",
            "idx_edges_to_name",
            "idx_symbols_rel_path",
            "idx_symbols_name",
        }
        if required_tables.issubset(existing_objs) and required_indexes.issubset(
            existing_objs
        ):
            self._migrate_schema()
            return

        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS files (
                rel_path TEXT PRIMARY KEY,
                mtime_ns INTEGER NOT NULL,
                content_sha256 TEXT NOT NULL,
                ast_sha256 TEXT NOT NULL,
                durability TEXT NOT NULL DEFAULT 'MEDIUM',
                changed_at INTEGER NOT NULL DEFAULT 1,
                verified_at INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS symbols (
                qual_id TEXT PRIMARY KEY,
                rel_path TEXT NOT NULL,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                ast_hash TEXT NOT NULL,
                signature TEXT NOT NULL,
                semantic_role TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS symbol_signatures (
                qual_id TEXT PRIMARY KEY,
                full_sig TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS graph_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS edges (
                from_qual TEXT NOT NULL,
                to_name TEXT NOT NULL,
                to_qual TEXT,
                kind TEXT NOT NULL,
                line INTEGER NOT NULL,
                resolved INTEGER NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
                name,
                rel_path,
                signature,
                kind,
                tokenize="unicode61 tokenchars '_'"
            );
            CREATE INDEX IF NOT EXISTS idx_edges_resolved_to_qual
                ON edges(resolved, to_qual, from_qual, kind);
            CREATE INDEX IF NOT EXISTS idx_edges_from_qual
                ON edges(from_qual, resolved, kind, to_qual);
            CREATE INDEX IF NOT EXISTS idx_edges_to_name
                ON edges(to_name);
            CREATE INDEX IF NOT EXISTS idx_symbols_rel_path
                ON symbols(rel_path);
            CREATE INDEX IF NOT EXISTS idx_symbols_name
                ON symbols(name);
            """
        )
        self._migrate_schema()
        self._conn.commit()

    def _migrate_schema(self) -> None:
        """Idempotently migrate legacy DBs to include Salsa columns and indexes."""
        cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(files)").fetchall()
        }
        changed = False
        if "durability" not in cols:
            self._conn.execute(
                "ALTER TABLE files ADD COLUMN durability TEXT NOT NULL DEFAULT 'MEDIUM'"
            )
            changed = True
        if "changed_at" not in cols:
            self._conn.execute(
                "ALTER TABLE files ADD COLUMN changed_at INTEGER NOT NULL DEFAULT 1"
            )
            changed = True
        if "verified_at" not in cols:
            self._conn.execute(
                "ALTER TABLE files ADD COLUMN verified_at INTEGER NOT NULL DEFAULT 1"
            )
            changed = True
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_edges_to_name ON edges(to_name)"
        )
        if changed:
            self._conn.commit()

    def _current_revision(self) -> int:
        """Return the current Salsa revision integer from graph_meta (default 0)."""
        row = self._conn.execute(
            "SELECT value FROM graph_meta WHERE key = 'revision'"
        ).fetchone()
        if row is None:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    def _bump_revision(self) -> int:
        """Increment and persist the Salsa revision integer in graph_meta."""
        next_rev = self._current_revision() + 1
        self._conn.execute(
            "INSERT OR REPLACE INTO graph_meta (key, value) VALUES ('revision', ?)",
            (str(next_rev),),
        )
        return next_rev

    def get_file_meta(self, rel_path: str) -> dict[str, object] | None:
        """Return stored file metadata and Salsa revision/durability fields."""
        norm = _strip_leading_dot_slash(rel_path)
        row = self._conn.execute(
            "SELECT mtime_ns, content_sha256, ast_sha256, durability, changed_at, verified_at "
            "FROM files WHERE rel_path = ?",
            (norm,),
        ).fetchone()
        if row is None:
            return None
        return {
            "mtime_ns": row[0],
            "content_sha256": row[1],
            "ast_sha256": row[2],
            "durability": row[3],
            "changed_at": row[4],
            "verified_at": row[5],
        }

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "RepoGraph":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _delete_file_rows(self, rel_path: str) -> None:
        cur = self._conn.cursor()
        rowids = [
            row[0]
            for row in cur.execute(
                "SELECT rowid FROM symbols WHERE rel_path = ?", (rel_path,)
            ).fetchall()
        ]
        if rowids:
            placeholders = ",".join("?" for _ in rowids)
            cur.execute(
                f"DELETE FROM symbols_fts WHERE rowid IN ({placeholders})", rowids
            )
        cur.execute(
            "DELETE FROM symbol_signatures WHERE qual_id IN (SELECT qual_id FROM symbols WHERE rel_path = ?)",
            (rel_path,),
        )
        cur.execute("DELETE FROM symbols WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM files WHERE rel_path = ?", (rel_path,))
        cur.execute(
            "DELETE FROM edges WHERE from_qual >= ? AND from_qual < ?",
            (f"{rel_path}::", f"{rel_path}:;"),
        )

    def _insert_parsed_file(
        self,
        parsed: _ParsedFile,
        *,
        revision: int = 1,
        durability: str | None = None,
    ) -> None:
        cur = self._conn.cursor()
        dur = durability if durability is not None else classify_durability(parsed.rel_path)
        cur.execute(
            "INSERT INTO files "
            "(rel_path, mtime_ns, content_sha256, ast_sha256, durability, changed_at, verified_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                parsed.rel_path,
                parsed.mtime_ns,
                parsed.content_sha256,
                parsed.ast_sha256,
                dur,
                revision,
                revision,
            ),
        )
        for sym in parsed.symbols:
            cur.execute(
                """
                INSERT INTO symbols
                    (qual_id, rel_path, name, kind, line, end_line, ast_hash, signature, semantic_role)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sym.qual_id,
                    sym.rel_path,
                    sym.name,
                    sym.kind,
                    sym.line,
                    sym.end_line,
                    sym.ast_hash,
                    sym.signature,
                    sym.semantic_role,
                ),
            )
            rowid = cur.lastrowid
            cur.execute(
                "INSERT OR REPLACE INTO symbol_signatures (qual_id, full_sig) VALUES (?, ?)",
                (sym.qual_id, sym.full_signature or sym.signature),
            )
            cur.execute(
                "INSERT INTO symbols_fts (rowid, name, rel_path, signature, kind) VALUES (?, ?, ?, ?, ?)",
                (rowid, sym.name, sym.rel_path, sym.signature, sym.kind),
            )
        for edge in parsed.edges:
            cur.execute(
                "INSERT INTO edges (from_qual, to_name, to_qual, kind, line, resolved) VALUES (?, ?, NULL, ?, ?, 0)",
                (edge.from_qual, edge.to_name, edge.kind, edge.line),
            )

    def _load_resolution_index(
        self,
    ) -> tuple[set[str], dict[str, dict[str, str]], dict[str, str | None]]:
        """Build file_set, symbols_by_file, and unique_symbol lookup from SQLite."""
        cur = self._conn.cursor()
        file_set = {row[0] for row in cur.execute("SELECT rel_path FROM files").fetchall()}
        symbols_by_file: dict[str, dict[str, str]] = {}
        name_counts: dict[str, list[str]] = {}
        for qual_id, rel_path, name in cur.execute(
            "SELECT qual_id, rel_path, name FROM symbols"
        ).fetchall():
            file_syms = symbols_by_file.setdefault(rel_path, {})
            # Prefer top-level symbols over class methods for bare name lookup
            sym_part = qual_id.split("::", 1)[1]
            if "." not in sym_part or name not in file_syms:
                file_syms[name] = qual_id
            if "." in sym_part:
                file_syms[sym_part] = qual_id
            name_counts.setdefault(name, []).append(qual_id)
        unique_symbols: dict[str, str | None] = {
            name: (quals[0] if len(quals) == 1 else None)
            for name, quals in name_counts.items()
        }
        return file_set, symbols_by_file, unique_symbols

    def _resolve_single_edge(
        self,
        from_qual: str,
        to_name: str,
        kind: str,
        file_set: set[str],
        symbols_by_file: dict[str, dict[str, str]],
        unique_symbols: dict[str, str | None],
        import_aliases: dict[str, tuple[str, str]],
        local_aliases: dict[str, tuple[str, str]] | None = None,
    ) -> str | None:
        from_rel = from_qual.split("::", 1)[0]
        from_sym = from_qual.split("::", 1)[1] if "::" in from_qual else ""

        if kind == "import":
            return _resolve_import_target(from_rel, to_name, file_set, symbols_by_file)

        # kind == "call"
        parts = to_name.split(".")
        first = parts[0]

        def _resolve_alias_entry(alias_entry: tuple[str, str]) -> str | None:
            raw_target, _alias_kind = alias_entry
            if len(parts) == 1:
                return _resolve_import_target(
                    from_rel, raw_target, file_set, symbols_by_file
                )
            # e.g. import pkg.mod as m; m.foo() -> target pkg.mod.foo
            combined = f"{raw_target}.{'.'.join(parts[1:])}"
            resolved = _resolve_import_target(
                from_rel, combined, file_set, symbols_by_file
            )
            if resolved is not None:
                return resolved
            # Fallback: resolve module itself if attr not indexed
            mod_resolved = _resolve_import_target(
                from_rel, raw_target, file_set, symbols_by_file
            )
            if mod_resolved is not None and "::" not in mod_resolved:
                sym_qual = symbols_by_file.get(mod_resolved, {}).get(parts[1])
                if sym_qual is not None:
                    return sym_qual
                return mod_resolved
            return None

        # 1. self.method / cls.method inside a class method
        if first in ("self", "cls") and len(parts) == 2 and "." in from_sym:
            cls_name = from_sym.split(".", 1)[0]
            candidate = symbols_by_file.get(from_rel, {}).get(f"{cls_name}.{parts[1]}")
            if candidate is not None:
                return candidate

        # 1b. Local import alias explicitly shadowing a same-file symbol
        if local_aliases and first in local_aliases:
            local_resolved = _resolve_alias_entry(local_aliases[first])
            if local_resolved is not None:
                return local_resolved

        # 2. Same-file symbol (exact dotted Class.method or top-level name)
        file_syms = symbols_by_file.get(from_rel, {})
        if to_name in file_syms:
            return file_syms[to_name]

        # 3. Imported alias or module
        alias_entry = import_aliases.get(first)
        if alias_entry is not None:
            resolved = _resolve_alias_entry(alias_entry)
            if resolved is not None:
                return resolved

        # 4. Unique repo-wide symbol name (bare call only)
        if len(parts) == 1:
            unique_qual = unique_symbols.get(first)
            if unique_qual is not None:
                return unique_qual

        return None

    def _resolve_edges(
        self,
        alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]],
        rowids_to_resolve: list[int] | None = None,
    ) -> None:
        file_set, symbols_by_file, unique_symbols = self._load_resolution_index()
        cur = self._conn.cursor()

        if rowids_to_resolve is None:
            rows = cur.execute(
                "SELECT rowid, from_qual, to_name, kind FROM edges"
            ).fetchall()
        elif not rowids_to_resolve:
            return
        else:
            unique_ids = sorted(set(rowids_to_resolve))
            rows = []
            # Chunk to stay well under SQLite SQLITE_MAX_VARIABLE_NUMBER (999)
            for idx in range(0, len(unique_ids), 500):
                chunk = unique_ids[idx : idx + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    cur.execute(
                        f"SELECT rowid, from_qual, to_name, kind FROM edges WHERE rowid IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )

        updates: list[tuple[str | None, int, int]] = []
        for rowid, from_qual, to_name, kind in rows:
            from_rel = from_qual.split("::", 1)[0]
            if kind == "call" and from_rel not in alias_cache:
                alias_cache[from_rel] = _read_import_aliases_from_disk(
                    self.repo_root / from_rel, from_rel
                )
            scoped = alias_cache.get(from_rel, {})
            module_qual = f"{from_rel}::<module>"
            module_aliases = scoped.get(module_qual, {})
            local_aliases = scoped.get(from_qual, {}) if from_qual != module_qual else {}
            aliases = {**module_aliases, **local_aliases} if local_aliases else module_aliases
            to_qual = self._resolve_single_edge(
                from_qual,
                to_name,
                kind,
                file_set,
                symbols_by_file,
                unique_symbols,
                aliases,
                local_aliases=local_aliases,
            )
            resolved = 1 if to_qual is not None else 0
            updates.append((to_qual, resolved, rowid))

        if updates:
            cur.executemany(
                "UPDATE edges SET to_qual = ?, resolved = ? WHERE rowid = ?",
                updates,
            )

    def build(self, repo_root: Path | str | None = None) -> int:
        """Clean rebuild of all Python files under ``repo_root``."""
        root = Path(repo_root).resolve() if repo_root is not None else self.repo_root
        self.repo_root = root

        if not self._is_memory and db_total_size_bytes(self.db_path) > self.max_db_bytes:
            self._reset_oversized_db()

        cur = self._conn.cursor()
        rev = self._bump_revision()
        cur.execute("DELETE FROM graph_meta WHERE key = 'build_complete'")
        cur.execute("DELETE FROM symbols_fts")
        cur.execute("DELETE FROM edges")
        cur.execute("DELETE FROM symbol_signatures")
        cur.execute("DELETE FROM symbols")
        cur.execute("DELETE FROM files")

        alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}
        self.last_parse_errors = {}
        parsed_count = 0
        seen_durabilities: set[str] = set()
        for rel_path in _walk_python_files(root):
            parsed, parse_err = _parse_python_file_with_error(root / rel_path, rel_path)
            if parse_err is not None:
                self.last_parse_errors[rel_path] = parse_err
                continue
            if parsed is None:
                continue
            dur = classify_durability(rel_path)
            seen_durabilities.add(dur)
            self._insert_parsed_file(parsed, revision=rev, durability=dur)
            alias_cache[rel_path] = parsed.import_aliases
            parsed_count += 1
            if not self._is_memory and parsed_count % 25 == 0:
                if self._estimated_db_bytes() > self.max_db_bytes:
                    self._reset_oversized_db()
                    self.last_stats = {
                        "backdated_count": 0,
                        "semantic_changed_count": 0,
                        "durability_skipped_high": 0,
                        "skipped_unchanged": 0,
                        "size_cap_exceeded": 1,
                    }
                    return 0

        if not self._is_memory and self._estimated_db_bytes() > self.max_db_bytes:
            self._reset_oversized_db()
            self.last_stats = {
                "backdated_count": 0,
                "semantic_changed_count": 0,
                "durability_skipped_high": 0,
                "skipped_unchanged": 0,
                "size_cap_exceeded": 1,
            }
            return 0

        self._resolve_edges(alias_cache, rowids_to_resolve=None)
        if not self._is_memory and self._estimated_db_bytes() > self.max_db_bytes:
            self._reset_oversized_db()
            self.last_stats = {
                "backdated_count": 0,
                "semantic_changed_count": 0,
                "durability_skipped_high": 0,
                "skipped_unchanged": 0,
                "size_cap_exceeded": 1,
            }
            return 0
        for dur in seen_durabilities:
            cur.execute(
                "INSERT OR REPLACE INTO graph_meta (key, value) VALUES (?, ?)",
                (f"rev_{dur}", str(rev)),
            )
        cur.execute(
            "INSERT OR REPLACE INTO graph_meta (key, value) VALUES ('build_complete', '1')"
        )
        self._conn.commit()
        self.last_stats = {
            "backdated_count": 0,
            "semantic_changed_count": parsed_count,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
        }
        return parsed_count

    def is_build_complete(self) -> bool:
        """Return True iff the last full build committed cleanly."""
        try:
            row = self._conn.execute(
                "SELECT value FROM graph_meta WHERE key = 'build_complete'"
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None and str(row[0]) == "1"

    def update_incremental(
        self,
        changed_paths: Iterable[str | Path],
        repo_root: Path | str | None = None,
    ) -> int:
        """Incrementally update modified, new, or deleted files and re-resolve touched edges."""
        root = Path(repo_root).resolve() if repo_root is not None else self.repo_root
        self.repo_root = root

        if not self._is_memory and self._estimated_db_bytes() > self.max_db_bytes:
            self._reset_oversized_db()
            self.last_stats = {
                "backdated_count": 0,
                "semantic_changed_count": 0,
                "durability_skipped_high": 0,
                "skipped_unchanged": 0,
                "size_cap_exceeded": 1,
            }
            return 0

        gitignore = _load_gitignore(root)
        normalized: list[str] = []
        seen_norm: set[str] = set()
        for raw_path in changed_paths:
            rel = _to_posix_rel(raw_path, root, gitignore=gitignore)
            if rel is None or not rel.endswith(".py") or rel in seen_norm:
                continue
            seen_norm.add(rel)
            normalized.append(rel)

        self.last_stats = {
            "backdated_count": 0,
            "semantic_changed_count": 0,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
        }
        if not normalized:
            return 0

        all_low_durability = all(
            classify_durability(rel) == DURABILITY_LOW for rel in normalized
        )

        cur = self._conn.cursor()
        existing_meta: dict[str, tuple[int, str, str, str, int, int]] = {}
        for idx in range(0, len(normalized), 500):
            chunk = normalized[idx : idx + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in cur.execute(
                f"SELECT rel_path, mtime_ns, content_sha256, ast_sha256, "
                f"durability, changed_at, verified_at FROM files WHERE rel_path IN ({placeholders})",
                chunk,
            ).fetchall():
                existing_meta[row[0]] = (row[1], row[2], row[3], row[4], row[5], row[6])

        alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}
        touched_files: set[str] = set()
        delta_sym_names: set[str] = set()
        added_or_deleted_stems: set[str] = set()
        parsed_count = 0
        backdated_count = 0
        semantic_changed_count = 0
        durability_skipped_high = 0
        skipped_unchanged = 0
        next_rev: int | None = None
        changed_durabilities: set[str] = set()

        def _ensure_rev() -> int:
            nonlocal next_rev
            if next_rev is None:
                next_rev = self._bump_revision()
            return next_rev

        for rel in normalized:
            dur = classify_durability(rel)
            if all_low_durability and dur == DURABILITY_HIGH:
                durability_skipped_high += 1
                continue

            full = root / rel
            if not full.is_file():
                self.last_parse_errors.pop(rel, None)
                if rel in existing_meta:
                    _ensure_rev()
                    changed_durabilities.add(dur)
                    for (name,) in cur.execute(
                        "SELECT name FROM symbols WHERE rel_path = ?", (rel,)
                    ).fetchall():
                        delta_sym_names.add(name)
                    self._delete_file_rows(rel)
                    touched_files.add(rel)
                    p = Path(rel)
                    added_or_deleted_stems.add(p.stem)
                    if p.name == "__init__.py" and p.parent.name:
                        added_or_deleted_stems.add(p.parent.name)
                continue

            try:
                stat = full.stat()
                raw_bytes = full.read_bytes()
            except OSError as exc:
                self.last_parse_errors[rel] = f"{type(exc).__name__}: {exc}"
                continue

            content_sha = hashlib.sha256(raw_bytes).hexdigest()
            prev = existing_meta.get(rel)
            if prev is not None and (prev[0], prev[1]) == (stat.st_mtime_ns, content_sha):
                self.last_parse_errors.pop(rel, None)
                skipped_unchanged += 1
                continue

            parsed, parse_err = _parse_python_file_with_error(
                full, rel, raw_bytes=raw_bytes, mtime_ns=stat.st_mtime_ns
            )
            if parse_err is not None:
                self.last_parse_errors[rel] = parse_err
            else:
                self.last_parse_errors.pop(rel, None)
            if parsed is not None and prev is not None and parsed.ast_sha256 == prev[2]:
                # Salsa early-cutoff backdating: whitespace/comment-only edit keeps changed_at unchanged.
                verified_rev = self._current_revision() + 1
                if next_rev is not None:
                    verified_rev = next_rev
                cur.execute(
                    "UPDATE files SET mtime_ns = ?, content_sha256 = ?, durability = ?, verified_at = ? "
                    "WHERE rel_path = ?",
                    (stat.st_mtime_ns, content_sha, dur, verified_rev, rel),
                )
                backdated_count += 1
                continue

            rev = _ensure_rev()
            changed_durabilities.add(dur)

            # Collect old (name, qual_id) pairs before deleting
            old_syms = set(
                cur.execute(
                    "SELECT name, qual_id FROM symbols WHERE rel_path = ?", (rel,)
                ).fetchall()
            )
            if prev is None:
                p = Path(rel)
                added_or_deleted_stems.add(p.stem)
                if p.name == "__init__.py" and p.parent.name:
                    added_or_deleted_stems.add(p.parent.name)

            self._delete_file_rows(rel)
            new_syms: set[tuple[str, str]] = set()
            if parsed is not None:
                self._insert_parsed_file(parsed, revision=rev, durability=dur)
                alias_cache[rel] = parsed.import_aliases
                new_syms = {(sym.name, sym.qual_id) for sym in parsed.symbols}
                parsed_count += 1
                semantic_changed_count += 1
            elif prev is not None:
                p = Path(rel)
                added_or_deleted_stems.add(p.stem)
                if p.name == "__init__.py" and p.parent.name:
                    added_or_deleted_stems.add(p.parent.name)

            for name, _qid in old_syms ^ new_syms:
                delta_sym_names.add(name)
            touched_files.add(rel)

        self.last_stats = {
            "backdated_count": backdated_count,
            "semantic_changed_count": semantic_changed_count,
            "durability_skipped_high": durability_skipped_high,
            "skipped_unchanged": skipped_unchanged,
        }

        if not touched_files:
            if backdated_count > 0:
                self._conn.commit()
            return 0

        # Collect rowids of all edges that could be affected by touched_files
        rowids_to_resolve: set[int] = set()
        affected_importers: set[str] = set()

        for tf in touched_files:
            prefix_lo = f"{tf}::"
            prefix_hi = f"{tf}:;"
            # Outgoing edges from touched file (newly inserted, need resolution)
            for (rowid,) in cur.execute(
                "SELECT rowid FROM edges WHERE from_qual >= ? AND from_qual < ?",
                (prefix_lo, prefix_hi),
            ).fetchall():
                rowids_to_resolve.add(rowid)
            # Incoming resolved edges pointing to touched file (UNION ALL forces covering-index seeks)
            for rowid, from_qual, kind in cur.execute(
                "SELECT rowid, from_qual, kind FROM edges "
                "WHERE resolved = 1 AND to_qual = ? "
                "UNION ALL "
                "SELECT rowid, from_qual, kind FROM edges "
                "WHERE resolved = 1 AND to_qual >= ? AND to_qual < ?",
                (tf, prefix_lo, prefix_hi),
            ).fetchall():
                rowids_to_resolve.add(rowid)
                if kind == "import":
                    affected_importers.add(from_qual.split("::", 1)[0])

        # Only scan other edges if symbols were added/removed/re-qualified or modules were added/deleted
        target_tokens = delta_sym_names | added_or_deleted_stems
        if target_tokens:
            for rowid, from_qual, to_name, kind in cur.execute(
                "SELECT rowid, from_qual, to_name, kind FROM edges"
            ).fetchall():
                if rowid in rowids_to_resolve:
                    continue
                tokens = to_name.lstrip(".").split(".")
                if any(tok in target_tokens for tok in tokens):
                    rowids_to_resolve.add(rowid)
                    if kind == "import":
                        affected_importers.add(from_qual.split("::", 1)[0])

        # If a file's import edge changed target, re-resolve its outgoing call edges too
        for imp_rel in affected_importers:
            if imp_rel in touched_files:
                continue
            for (rowid,) in cur.execute(
                "SELECT rowid FROM edges "
                "WHERE from_qual >= ? AND from_qual < ? AND kind = 'call'",
                (f"{imp_rel}::", f"{imp_rel}:;"),
            ).fetchall():
                rowids_to_resolve.add(rowid)

        self._resolve_edges(alias_cache, rowids_to_resolve=list(rowids_to_resolve))
        if next_rev is not None:
            for dur in changed_durabilities:
                cur.execute(
                    "INSERT OR REPLACE INTO graph_meta (key, value) VALUES (?, ?)",
                    (f"rev_{dur}", str(next_rev)),
                )
        self._conn.commit()
        return parsed_count

    def refresh_by_durability(
        self,
        changed_paths: Iterable[str | Path],
        repo_root: Path | str | None = None,
    ) -> dict[str, int]:
        """Run incremental update and return Salsa durability/backdating metrics."""
        paths = list(changed_paths)
        root = Path(repo_root).resolve() if repo_root is not None else self.repo_root
        all_low = True
        for raw_path in paths:
            rel = _to_posix_rel(raw_path, root)
            if rel is not None and classify_durability(rel) != DURABILITY_LOW:
                all_low = False
                break
        parsed_count = self.update_incremental(paths, repo_root=root)
        return {
            "parsed_count": parsed_count,
            "backdated_count": self.last_stats.get("backdated_count", 0),
            "semantic_changed_count": self.last_stats.get("semantic_changed_count", 0),
            "durability_skipped_high": self.last_stats.get("durability_skipped_high", 0),
            "revision": self._current_revision(),
            "high_durability_scanned": 0 if all_low else 1,
        }

    def search_bm25f(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Search indexed symbols using weighted FTS5 BM25F with confidence scoring."""
        tokens = _TOKEN_RE.findall(query)
        if not tokens or limit <= 0:
            return []

        quoted = [f'"{tok}"' for tok in tokens]
        sql = """
            SELECT s.qual_id, s.rel_path, s.name, s.kind, s.line,
                   bm25(symbols_fts, 10.0, 2.0, 3.0, 1.0) AS bm25_raw
            FROM symbols_fts
            JOIN symbols s ON s.rowid = symbols_fts.rowid
            WHERE symbols_fts MATCH ?
        """
        cur = self._conn.cursor()
        and_expr = " ".join(quoted)
        rows = cur.execute(sql, (and_expr,)).fetchall()
        if not rows and len(quoted) > 1:
            or_expr = " OR ".join(quoted)
            rows = cur.execute(sql, (or_expr,)).fetchall()
        if not rows:
            return []

        query_lower = query.strip().lower()
        scored: list[tuple[float, str, str, str, str, int, float]] = []
        for qual_id, rel_path, name, kind, line, bm25_raw in rows:
            raw_val = float(bm25_raw)
            pos_score = max(1e-9, -raw_val)
            if name.lower() == query_lower:
                pos_score *= 1.03
            if kind == "class":
                pos_score *= 1.01
            scored.append((pos_score, qual_id, rel_path, name, kind, int(line), raw_val))

        scored.sort(key=lambda item: (-item[0], item[1]))
        top1_score = scored[0][0]
        if len(scored) == 1:
            gap_top2 = 1.0
        else:
            top2_score = scored[1][0]
            gap_top2 = max(0.0, (top1_score - top2_score) / top1_score)

        clarity = max(0.0, min(30.0, math.sqrt(gap_top2) * 40.0 - 8.0))
        hits: list[SearchHit] = []
        for boosted, qual_id, rel_path, name, kind, line, raw_val in scored[:limit]:
            normalized = boosted / top1_score
            confidence = round(min(100.0, normalized * 70.0 + clarity), 2)
            hits.append(
                SearchHit(
                    qual_id=qual_id,
                    bm25_raw=raw_val,
                    normalized=normalized,
                    gap_top2=gap_top2,
                    confidence=confidence,
                    rel_path=rel_path,
                    name=name,
                    kind=kind,
                    line=line,
                    clarity=clarity,
                )
            )
        return hits

    def _resolve_symbol_arg(self, sym: str) -> str:
        cur = self._conn.cursor()
        row = cur.execute(
            "SELECT qual_id FROM symbols WHERE qual_id = ?", (sym,)
        ).fetchone()
        if row is not None:
            return str(row[0])
        matches = cur.execute(
            "SELECT qual_id FROM symbols WHERE name = ?", (sym,)
        ).fetchall()
        if len(matches) == 1:
            return str(matches[0][0])
        return sym

    def callers(self, sym: str) -> list[str]:
        """Return sorted unique ``from_qual`` values of resolved edges targeting ``sym``."""
        target = self._resolve_symbol_arg(sym)
        rows = self._conn.execute(
            "SELECT DISTINCT from_qual FROM edges WHERE resolved = 1 AND to_qual = ? ORDER BY from_qual",
            (target,),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def callees(self, sym: str) -> list[str]:
        """Return sorted unique ``to_qual`` values of resolved edges originating from ``sym``."""
        source = self._resolve_symbol_arg(sym)
        rows = self._conn.execute(
            "SELECT DISTINCT to_qual FROM edges WHERE resolved = 1 AND from_qual = ? AND to_qual IS NOT NULL ORDER BY to_qual",
            (source,),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def impact(self, rel_paths: Iterable[str | Path], max_depth: int = 3) -> set[str]:
        """Compute transitive reverse-dependency file impact set up to ``max_depth`` hops."""
        seeds: list[str] = []
        visited: set[str] = set()
        for raw_path in rel_paths:
            rel = _to_posix_rel(raw_path, self.repo_root)
            if rel is None:
                fallback = _strip_leading_dot_slash(str(raw_path))
                if fallback:
                    rel = fallback
            if rel and rel not in visited:
                visited.add(rel)
                seeds.append(rel)

        if not seeds or max_depth <= 0:
            return visited

        cur = self._conn.cursor()
        queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
        while queue:
            current, depth = queue.popleft()
            if depth >= max_depth:
                continue
            rows = cur.execute(
                "SELECT from_qual FROM edges "
                "WHERE resolved = 1 AND to_qual = ? AND kind IN ('call', 'import') "
                "UNION ALL "
                "SELECT from_qual FROM edges "
                "WHERE resolved = 1 AND to_qual >= ? AND to_qual < ? AND kind IN ('call', 'import')",
                (current, f"{current}::", f"{current}:;"),
            ).fetchall()
            dependents = {
                str(r[0]).split("::", 1)[0] for r in rows
            }
            dependents.discard(current)
            for dependent in sorted(dependents):
                if dependent not in visited:
                    visited.add(dependent)
                    queue.append((dependent, depth + 1))

        return visited

    def impact_tests(
        self,
        changed_paths: Iterable[str | Path],
        *,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        """Compute impacted files and filtered test files for ``changed_paths``."""
        changed_list = list(changed_paths)
        self.update_incremental(changed_list, repo_root=self.repo_root)
        impacted_files = sorted(self.impact(changed_list, max_depth=max_depth))
        impacted_tests = [
            p
            for p in impacted_files
            if _is_test_file(p) and (self.repo_root / p).is_file()
        ]
        return {
            "impacted_files": impacted_files,
            "impacted_tests": impacted_tests,
            "parse_errors": dict(self.last_parse_errors),
            "max_depth": int(max_depth),
        }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and query the SQLite FTS5 repository code graph."
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    parser.add_argument(
        "--db",
        default=None,
        help="Optional SQLite DB path (default: <repo>/.ops/cache/code_graph.db)",
    )
    parser.add_argument("--build", action="store_true", help="Perform a clean rebuild")
    parser.add_argument("--search", default=None, help="BM25F symbol search query")
    parser.add_argument(
        "--impact",
        nargs="+",
        default=None,
        help="Relative file paths for reverse-dependency impact",
    )
    parser.add_argument(
        "--impact-tests",
        nargs="+",
        default=None,
        help="Relative file paths for reverse-dependency impacted test discovery",
    )
    parser.add_argument("--callers", default=None, help="List callers for symbol")
    parser.add_argument("--callees", default=None, help="List callees for symbol")
    parser.add_argument("--limit", type=int, default=10, help="Search result limit")
    parser.add_argument("--max-depth", type=int, default=3, help="Impact BFS max depth")
    parser.add_argument("--json", action="store_true", help="Output results as JSON")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    return parser


def _summarize_output(output: dict[str, object]) -> dict[str, int]:
    """Convert CLI output mapping to compact integer counts."""
    summary: dict[str, int] = {}
    for key, val in output.items():
        if isinstance(val, (list, dict)):
            summary[key] = len(val)
        elif isinstance(val, int) and not isinstance(val, bool):
            summary[key] = val
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for building and querying :class:`RepoGraph`."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = Path(args.repo).resolve()
    only_impact_tests = (
        args.db is None
        and args.impact_tests is not None
        and not args.build
        and args.search is None
        and args.impact is None
        and args.callers is None
        and args.callees is None
    )
    if args.db:
        graph = RepoGraph(args.db, repo_root=repo_root)
    elif only_impact_tests:
        graph = RepoGraph.open_for_impact(repo_root, persist=True)
    else:
        graph = RepoGraph.for_repo(repo_root)
    with graph:
        output: dict[str, object] = {}
        if args.build:
            output["built_files"] = graph.build(repo_root)
        if args.search is not None:
            hits = graph.search_bm25f(args.search, limit=args.limit)
            output["search"] = [
                {
                    "qual_id": h.qual_id,
                    "bm25_raw": h.bm25_raw,
                    "normalized": h.normalized,
                    "gap_top2": h.gap_top2,
                    "confidence": h.confidence,
                    "rel_path": h.rel_path,
                    "name": h.name,
                    "kind": h.kind,
                    "line": h.line,
                    "clarity": h.clarity,
                }
                for h in hits
            ]
        if args.impact is not None:
            output["impact"] = sorted(graph.impact(args.impact, max_depth=args.max_depth))
        if args.impact_tests is not None:
            if not graph.is_build_complete():
                graph.build(repo_root)
            res = graph.impact_tests(args.impact_tests, max_depth=args.max_depth)
            output["impacted_files"] = res["impacted_files"]
            output["impacted_tests"] = res["impacted_tests"]
            output["parse_errors"] = res["parse_errors"]
            output["max_depth"] = res["max_depth"]
        if args.callers is not None:
            output["callers"] = graph.callers(args.callers)
        if args.callees is not None:
            output["callees"] = graph.callees(args.callees)

        if not output:
            parser.print_help()
            return 1

        if args.summary:
            summary = _summarize_output(output)
            emit_summary(summary)
        elif args.json:
            print(json.dumps(output, indent=2))
        else:
            for key, val in output.items():
                print(f"{key}: {val}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
