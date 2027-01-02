"""Shared constants, catalogs, deterministic S0 regexes, and SSOT model resolvers."""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
SMARTSCRIPT_SCHEMA_VERSION = "smartscript.v2"
SMARTSCRIPT_RELPATH = Path("smartscripts") / "ci_failure_triage.smartscript.json"
GRAVEYARD_SCHEMA_VERSION = "2.0"
GRAVEYARD_JSONL_RELPATH = Path(".ops") / "graveyard.jsonl"
GRAVEYARD_INDEX_RELPATH = Path(".ops") / "graveyard_scars_index.json"
MAX_HINTS_PER_FAILURE = 5
MAX_ACTIVE_SCARS_CAP = 200
MAX_ADVICE_CHARS = 200

FAILURE_CLASSES: tuple[str, ...] = (
    "oss_shield_pi001",
    "module_not_found",
    "sys_path_mutation",
    "lint_hygiene",
    "timeout_flake",
    "test_regression",
    "unknown",
)

SEVERITY_BY_FAILURE_CLASS: dict[str, str] = {
    "oss_shield_pi001": "P1",
    "module_not_found": "P1",
    "sys_path_mutation": "P1",
    "test_regression": "P1",
    "lint_hygiene": "P2",
    "timeout_flake": "P2",
    "unknown": "P2",
}

_GRAVEYARD_LOCK = threading.Lock()
_FRICTION_FAMILIES_LOCK = threading.Lock()

FRICTION_FAMILIES_RELPATH = Path(".ops") / "friction_families.jsonl"

FAILURE_FAMILY_CATALOG: dict[str, dict[str, Any]] = {
    "oss_shield_hit": {
        "offending_gap": "OSS-Shield / PI-001 / policy or secret-scan violation reached CI before local pre-push screening caught it.",
        "recommended_permanent_fix": "Add or tighten the offending pattern rule in scripts/oss_shield_check.py and run it automatically in local pre-push CI (fractalpus/ci_local.py).",
        "target_files": ["scripts/oss_shield_check.py", "fractalpus/ci_local.py"],
    },
    "bare_scripts_import": {
        "offending_gap": "An unguarded top-level `from scripts` / `import scripts` import failed outside repo-root sys.path context.",
        "recommended_permanent_fix": "Replace bare `scripts` imports with package-safe sibling loading via scripts/_sibling_loader.py and enforce via tests/test_no_bare_scripts_import.py.",
        "target_files": ["tests/test_no_bare_scripts_import.py", "scripts/_sibling_loader.py"],
    },
    "sys_path_mutation": {
        "offending_gap": "Code or tests mutated `sys.path` via `insert`/`append`, violating process isolation hygiene.",
        "recommended_permanent_fix": "Remove `sys.path.insert`/`sys.path.append` mutations in favor of scripts/_sibling_loader.py or importlib helpers and enforce via tests/test_no_sys_path_mutations.py.",
        "target_files": ["tests/test_no_sys_path_mutations.py", "scripts/_sibling_loader.py"],
    },
    "missing_wheel_package": {
        "offending_gap": "A runtime module or package is missing from the built wheel distribution under `PYTHONPATH=\"\"`.",
        "recommended_permanent_fix": "Declare the missing package/module in pyproject.toml packaging configuration and assert wheel importability in tests/test_packaging_and_hygiene.py.",
        "target_files": ["pyproject.toml", "tests/test_packaging_and_hygiene.py"],
    },
    "stale_worktree_lock": {
        "offending_gap": "A stale git `index.lock`, active worktree lease, or `TrainLockHeldError` blocked merge-train or worktree operations.",
        "recommended_permanent_fix": "Harden stale-lock detection, PID liveness checks, and lock cleanup in fractalpus/train_state.py and scripts/merge_train.py.",
        "target_files": ["fractalpus/train_state.py", "scripts/merge_train.py"],
    },
    "lint_hygiene": {
        "offending_gap": "Repository hygiene, anti-theater, stub audit, or lint/type checks reported a policy violation.",
        "recommended_permanent_fix": "Fix the reported hygiene/lint rule and wire the failing check into local pre-push gates (scripts/check_public_hygiene.py, scripts/anti_theater_guard.py).",
        "target_files": ["scripts/check_public_hygiene.py", "scripts/anti_theater_guard.py"],
    },
    "timeout_flake": {
        "offending_gap": "A check timed out, hit a deadline, or suffered a transient connection reset / flake.",
        "recommended_permanent_fix": "Identify the slow or nondeterministic step, bound retries or increase isolation timeouts in fractalpus/ci_local.py, and remove flaky external waits.",
        "target_files": ["fractalpus/ci_local.py"],
    },
    "test_regression": {
        "offending_gap": "A pytest test assertion or runtime check regressed on the branch.",
        "recommended_permanent_fix": "Reproduce the failing nodeid(s) locally, fix the root-cause defect, and verify the real behavioral repro exits 0 (delete brittle mock/change-detector tests instead of preserving slop).",
        "target_files": ["tests/"],
    },
    "module_not_found": {
        "offending_gap": "A Python module or package import failed during CI execution.",
        "recommended_permanent_fix": "Verify module packaging, import path, and dependency declaration, then re-run the failing check.",
        "target_files": ["pyproject.toml"],
    },
    "unknown": {
        "offending_gap": "CI failure could not be classified (offline mode, missing API keys, or unrecognized symptom).",
        "recommended_permanent_fix": "Run live 3-gear triage (S1 Jev + S2 OpenRouter) or inspect the raw CI logs manually to identify the root cause.",
        "target_files": [],
    },
}

_FAMILY_TO_LEGACY_CLASS: dict[str, str] = {
    "oss_shield_hit": "oss_shield_pi001",
    "bare_scripts_import": "module_not_found",
    "missing_wheel_package": "module_not_found",
    "module_not_found": "module_not_found",
    "sys_path_mutation": "sys_path_mutation",
    "lint_hygiene": "lint_hygiene",
    "timeout_flake": "timeout_flake",
    "test_regression": "test_regression",
    "stale_worktree_lock": "unknown",
    "unknown": "unknown",
}

_FAILING_CHECK_STATES: frozenset[str] = frozenset(
    {
        "FAILURE",
        "FAILED",
        "ERROR",
        "TIMED_OUT",
        "STARTUP_FAILURE",
        "ACTION_REQUIRED",
        "CANCELLED",
    }
)

# ---------------------------------------------------------------------------
# Deterministic S0 regexes (exact formal invariants ONLY — ZERO semantic
# classification regexes).
# ---------------------------------------------------------------------------

_TRACEBACK_ANCHOR_RE = re.compile(r'File\s+"([^"\r\n]+)",\s*line\s+(\d+)')
_PATH_LINE_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])((?:[A-Za-z]:[\\/])?[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.[A-Za-z][A-Za-z0-9_]{0,10}):(\d+)(?!\d)"
)
_TEST_ANCHOR_RE = re.compile(r"(?:^|/)tests/test_[^:/\s]+\.py$")

# Pytest/CI failure parsing regexes (exact log grammar)
_FAILED_RE = re.compile(r"^\s*FAILED\s+(\S+)(?:\s+-\s+(.*?))?\s*$")
_SECTION_HEADER_RE = re.compile(r"^\s*_{3,}\s+(.+?)\s+_{3,}\s*$")
_BANNER_RE = re.compile(r"^\s*={3,}\s+.+?\s+={3,}\s*$")
_E_LINE_RE = re.compile(r"^\s*E\s+(.+?)\s*$")
_ERROR_LINE_RE = re.compile(
    r"^\s*((?:AssertionError|ValueError|TypeError|KeyError|IndexError|"
    r"RuntimeError|AttributeError|ImportError|ModuleNotFoundError|"
    r"FileNotFoundError|OSError|PermissionError|TimeoutError|"
    r"ZeroDivisionError|StopIteration|NameError|SyntaxError|Exception)"
    r":\s*.+?)\s*$"
)

# Normalization regexes for deterministic SHA-256 fingerprinting
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{12,}\b")
_LINE_NUM_WORD_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_COLON_LINE_RE = re.compile(r":\d+(?::\d+)?\b")
_FOUR_PLUS_DIGITS_RE = re.compile(r"\b\d{4,}\b")
_SYMBOL_TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_INDEX_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")

# ---------------------------------------------------------------------------
# Safety / sandbox constants for S2 read-only exploration tools
# ---------------------------------------------------------------------------

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        ".worktrees",
    }
)

_FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    ".env",
    "credentials",
    "secrets.json",
    "secret",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    "id_rsa",
    "id_ed25519",
    ".ops/captures",
    "captures/",
)

_S2_TOOL_MANIFEST: tuple[dict[str, Any], ...] = (
    {
        "tool": "read_file",
        "args": {
            "path": "repo-relative path",
            "start_line": "optional int",
            "end_line": "optional int",
        },
        "description": "Read a non-secret file inside repo_root (optionally line-sliced).",
    },
    {
        "tool": "search_code",
        "args": {"query": "literal substring", "path_prefix": "optional repo-relative prefix"},
        "description": "Search across fractalpus/, scripts/, and tests/ for references or patterns.",
    },
    {
        "tool": "list_files",
        "args": {"path_prefix": "optional repo-relative directory prefix"},
        "description": "List non-secret files under a directory inside repo_root.",
    },
    {
        "tool": "git_log",
        "args": {"path": "optional repo-relative path", "limit": "optional int (default 5)"},
        "description": "Read recent git commit one-liners for the repository or a specific file.",
    },
)


def _resolve_jev_model() -> str:
    """Resolve the hosted Jev S1 model slug from SSOT without hardcoded literals."""
    try:
        from scripts import config_loader as _cfg_loader

        slug = getattr(_cfg_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        load_cfg = getattr(_cfg_loader, "load_config", None)
        if callable(load_cfg):
            cfg = load_cfg()
            if isinstance(cfg, Mapping):
                jev_cfg = cfg.get("jev")
                if isinstance(jev_cfg, Mapping):
                    cfg_model = jev_cfg.get("model")
                    if isinstance(cfg_model, str) and cfg_model.strip():
                        return cfg_model.strip()
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        _LOG.debug("Jev model config lookup skipped: %s", exc)

    from fractalpus import jev_adapter as _ja

    return str(getattr(_ja, "DEFAULT_MODEL", "")).strip()


def _resolve_openrouter_floor_model() -> str:
    """Resolve the OpenRouter ``:floor`` model slug from the SSOT module."""
    from fractalpus.intel.openrouter_client import OPENROUTER_DEEPSEEK_V41_1214_MODEL

    base = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    return base if base.endswith(":floor") else f"{base}:floor"


def load_smartscript_spec(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Load the ``smartscript.v2`` DAG definition for CI failure triage."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root).resolve() / SMARTSCRIPT_RELPATH)
    candidates.append(Path(__file__).resolve().parent.parent.parent / SMARTSCRIPT_RELPATH)
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    raise FileNotFoundError(f"SmartScript spec not found at {candidates[0]}")
