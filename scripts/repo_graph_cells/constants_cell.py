"""Layer 0: Constants, dataclasses, and pure helper functions for repo_graph."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        import importlib.util as _importlib_util

        _se_path = Path(__file__).resolve().parent.parent / "summary_emitter.py"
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
class _GitignoreRule:
    regex: re.Pattern[str]
    negated: bool
    dir_only: bool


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
