"""Shared constants, regexes, dataclasses, and small helpers for phase4_cells."""

from __future__ import annotations

import builtins
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Mapping

from fractalpus.autopilot.phase4_cells import get_facade_module
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _facade_attr(name: str, default: Any) -> Any:
    mod = get_facade_module()
    return getattr(mod, name, default) if mod is not None else default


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

_COMMON_METHOD_SKIP: frozenset[str] = frozenset({
    "get", "set", "keys", "values", "items", "pop", "append", "update",
    "strip", "split", "join", "format", "read", "write", "close", "open",
    "len", "str", "int", "float", "bool", "list", "dict", "map", "filter",
    "reduce", "push", "shift", "slice", "find", "match", "replace",
    "toString", "valueOf", "clone", "default", "new", "from", "into",
})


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


@dataclass(frozen=True)
class _TsFuncSig:
    name: str
    file_path: str
    line: int
    min_args: int
    max_args: int | None
    destructured_obj_keys: dict[int, frozenset[str]]


@dataclass(frozen=True)
class _SemanticSegment:
    kind: str  # "header" | "import" | "decl" | "other"
    key: str
    text: str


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
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout_s}s: {' '.join(cmd)}"
    except OSError as exc:
        return 127, "", f"Failed to execute {cmd[0]}: {exc}"


__all__ = [
    "AST_MERGE_DRIVERS",
    "Phase4GateResult",
    "SemanticViolation",
    "SemistructuredMergeResult",
    "_ALL_EXTS",
    "_COMMON_METHOD_SKIP",
    "_CONFLICT_MARKER_RE",
    "_GO_EXTS",
    "_GO_FUNC_DECL_RE",
    "_GO_IMPORT_ITEM_RE",
    "_GO_IMPORT_SINGLE_RE",
    "_GO_METHOD_DECL_RE",
    "_GO_MOD_MODULE_RE",
    "_GO_PKG_RE",
    "_GO_TYPE_DECL_RE",
    "_GO_VAR_CONST_RE",
    "_PY_BUILTINS",
    "_PY_EXTS",
    "_PY_OVERLOAD_DECORATORS",
    "_PyFuncSig",
    "_RS_EXTS",
    "_RS_FN_DECL_RE",
    "_RS_ITEM_DECL_RE",
    "_RS_MOD_DECL_RE",
    "_RS_USE_RE",
    "_RS_USE_START_RE",
    "_SKIP_DIRS",
    "_SemanticSegment",
    "_TS_ARROW_DECL_RE",
    "_TS_CLASS_DECL_RE",
    "_TS_EXPORT_NAMED_RE",
    "_TS_EXTS",
    "_TS_EXT_ORDER",
    "_TS_FUNC_DECL_RE",
    "_TS_IMPORT_FROM_RE",
    "_TS_REEXPORT_FROM_RE",
    "_TS_TYPE_DECL_RE",
    "_TS_VAR_DECL_RE",
    "_TsFuncSig",
    "_detect_lang",
    "_facade_attr",
    "_norm_rel",
    "_run_cmd",
]
