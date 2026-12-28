"""3-Gear Composable CI failure triage facade and sniper-brief generator.

Implements the Founder Axiom: *"Regex is dead, long live Regex."*
- **Gear 0 (S0, deterministic):** Exact formal invariants only — failing pytest
  nodeids, section headers, ``E `` lines, error headers, ``file:line`` anchors,
  and deterministic SHA-256 fingerprint normalization.
- **Gear 1 (S1, hosted Jev):** Calibrated ``choice`` + ``score`` CI failure
  family classification replacing brittle semantic classification regexes.
- **Gear 2 (S2, OpenRouter ``:floor``):** Crisp root-cause compression and
  actionable fix prescription with full architectural neighborhood context,
  SHA-256 disk cache, and a curiosity-driven multi-turn read-only exploration
  tool loop (``read_file``, ``search_code``, ``list_files``, ``git_log``).

Delegates S2 execution to ``fractalpus.smartscripts.agentic_engine.SmartScriptAgenticEngine``
when importable on ``main``, with one clean thin fallback adapter shim otherwise.
All public CLI and Python APIs are preserved as thin facades over
``smartscripts/ci_failure_triage.smartscript.json``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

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

_TRACEBACK_ANCHOR_RE = re.compile(
    r'File\s+"([^"\r\n]+)",\s*line\s+(\d+)'
)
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
        "args": {"path": "repo-relative path", "start_line": "optional int", "end_line": "optional int"},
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

# ---------------------------------------------------------------------------
# Model slug SSOT resolution (zero hardcoded model literals)
# ---------------------------------------------------------------------------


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
    except Exception:
        pass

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
    candidates.append(Path(__file__).resolve().parent.parent / SMARTSCRIPT_RELPATH)
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    raise FileNotFoundError(f"SmartScript spec not found at {candidates[0]}")


# ---------------------------------------------------------------------------
# Deterministic S0 helpers
# ---------------------------------------------------------------------------


def _normalize_path(raw_path: str) -> str:
    return raw_path.replace("\\", "/")


def _flatten_json_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _flatten_json_strings(v, out)
    elif isinstance(value, list):
        for item in value:
            _flatten_json_strings(item, out)


def _prepare_searchable_text(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return text
        if isinstance(parsed, (dict, list)):
            parts: list[str] = []
            _flatten_json_strings(parsed, parts)
            if parts:
                return text + "\n" + "\n".join(parts)
    return text


def extract_anchors(text: str, limit: int = 20) -> list[str]:
    """Extract unique ``file:line`` anchors from tracebacks and path:line tokens."""
    if limit <= 0:
        return []

    anchors: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str, line_no: str) -> None:
        normalized = f"{_normalize_path(raw_path)}:{line_no}"
        if normalized not in seen:
            seen.add(normalized)
            anchors.append(normalized)

    for match in _TRACEBACK_ANCHOR_RE.finditer(text):
        _add(match.group(1), match.group(2))
        if len(anchors) >= limit:
            return anchors

    for match in _PATH_LINE_ANCHOR_RE.finditer(text):
        _add(match.group(1), match.group(2))
        if len(anchors) >= limit:
            return anchors

    return anchors


def _extract_pytest_sections(text: str) -> dict[str, list[str]]:
    """Extract concise hint lines keyed by pytest failure section header."""
    sections: dict[str, list[str]] = {}
    current_name: str | None = None
    current_hints: list[str] = []

    def _flush() -> None:
        if current_name is not None and current_hints:
            existing = sections.setdefault(current_name, [])
            for hint in current_hints:
                if hint not in existing and len(existing) < MAX_HINTS_PER_FAILURE:
                    existing.append(hint)

    for raw_line in text.splitlines():
        header_match = _SECTION_HEADER_RE.match(raw_line)
        if header_match:
            _flush()
            current_name = header_match.group(1).strip()
            current_hints = []
            continue

        if _BANNER_RE.match(raw_line):
            _flush()
            current_name = None
            current_hints = []
            continue

        if current_name is None or len(current_hints) >= MAX_HINTS_PER_FAILURE:
            continue

        e_match = _E_LINE_RE.match(raw_line)
        if e_match:
            hint = e_match.group(1).strip()
            if hint and hint not in current_hints:
                current_hints.append(hint)
            continue

        err_match = _ERROR_LINE_RE.match(raw_line)
        if err_match:
            hint = err_match.group(1).strip()
            if hint and hint not in current_hints:
                current_hints.append(hint)

    _flush()
    return sections


def _match_pytest_hints(nodeid: str, sections: dict[str, list[str]]) -> list[str]:
    """Match pytest failure section hints to a nodeid."""
    if not sections:
        return []

    parts = nodeid.split("::")
    test_parts = parts[1:] if len(parts) > 1 else parts
    candidates: list[str] = []
    if test_parts:
        joined = ".".join(test_parts)
        candidates.append(joined)
        last = test_parts[-1]
        if last not in candidates:
            candidates.append(last)
        base = last.split("[", 1)[0]
        if base not in candidates:
            candidates.append(base)
        joined_base = joined.split("[", 1)[0]
        if joined_base not in candidates:
            candidates.append(joined_base)

    for candidate in candidates:
        if candidate in sections:
            return list(sections[candidate][:MAX_HINTS_PER_FAILURE])

    for candidate in candidates:
        for header, hints in sections.items():
            if header.endswith(f".{candidate}") or header.startswith(f"{candidate}["):
                return list(hints[:MAX_HINTS_PER_FAILURE])

    return []


def parse_pytest_failures(text: str) -> dict[str, Any]:
    """Parse pytest/CI logs into structured failure nodeids, summaries, hints, and repro commands."""
    seen: dict[str, str] = {}
    order: list[str] = []

    for raw_line in text.splitlines():
        match = _FAILED_RE.match(raw_line)
        if not match:
            continue
        nodeid = match.group(1).strip()
        summary = (match.group(2) or "").strip()
        if nodeid not in seen:
            seen[nodeid] = summary
            order.append(nodeid)
        elif not seen[nodeid] and summary:
            seen[nodeid] = summary

    sections = _extract_pytest_sections(text)
    failures: list[dict[str, Any]] = []
    for nodeid in order:
        failures.append(
            {
                "nodeid": nodeid,
                "summary": seen[nodeid],
                "hints": _match_pytest_hints(nodeid, sections),
                "repro_command": f"pytest {nodeid} -q",
            }
        )

    return {
        "failure_count": len(order),
        "nodeids": order,
        "failures": failures,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_symptom_text(text: str, max_len: int = 240) -> str:
    """Normalize variable tokens (hex, line numbers, 4+-digit ints) to <N>."""
    normalized = str(text or "").replace("\\", "/")
    normalized = _HEX_ADDR_RE.sub("<N>", normalized)
    normalized = _LONG_HEX_RE.sub("<N>", normalized)
    normalized = _LINE_NUM_WORD_RE.sub("line <N>", normalized)
    normalized = _COLON_LINE_RE.sub(":<N>", normalized)
    normalized = _FOUR_PLUS_DIGITS_RE.sub("<N>", normalized)
    normalized = " ".join(normalized.split())
    return normalized[:max_len]


def _load_graveyard_graph_module() -> Any | None:
    """Best-effort import of sibling scripts.graveyard_graph without hard coupling."""
    try:
        from scripts import graveyard_graph  # type: ignore[import-not-found]
        return graveyard_graph
    except Exception:
        pass
    try:
        import graveyard_graph  # type: ignore[import-not-found]
        return graveyard_graph
    except Exception:
        return None


def compute_fingerprint(
    symptom: str,
    file_globs: list[str] | tuple[str, ...] = (),
    tools: list[str] | tuple[str, ...] = (),
    symbols: list[str] | tuple[str, ...] = (),
    *,
    source: str = "ci_failure",
) -> str:
    """Compute a deterministic sha256:<hex64> scar fingerprint."""
    norm_symptom = _normalize_symptom_text(symptom, max_len=240)
    norm_globs = sorted({str(g).replace("\\", "/").strip() for g in file_globs if str(g).strip()})
    norm_tools = sorted({str(t).strip() for t in tools if str(t).strip()})
    norm_symbols = sorted({str(s).strip() for s in symbols if str(s).strip()})

    gg = _load_graveyard_graph_module()
    if gg is not None:
        fn = getattr(gg, "compute_scar_fingerprint", None)
        if callable(fn):
            try:
                sig = inspect.signature(fn)
                params = set(sig.parameters)
                if {"source", "symptom_pattern", "file_globs", "tools", "symbols"} <= params:
                    candidate = fn(
                        source=source,
                        symptom_pattern=norm_symptom,
                        file_globs=norm_globs,
                        tools=norm_tools,
                        symbols=norm_symbols,
                    )
                elif {"source", "symptom", "file_globs", "tools", "symbols"} <= params:
                    candidate = fn(
                        source=source,
                        symptom=norm_symptom,
                        file_globs=norm_globs,
                        tools=norm_tools,
                        symbols=norm_symbols,
                    )
                else:
                    candidate = fn(source, norm_symptom, norm_globs, norm_tools, norm_symbols)
                if (
                    isinstance(candidate, str)
                    and candidate.startswith("sha256:")
                    and len(candidate) == 71
                ):
                    return candidate
            except Exception:
                pass

    payload = json.dumps(
        {
            "source": source,
            "symptom": norm_symptom,
            "file_globs": norm_globs,
            "tools": norm_tools,
            "symbols": norm_symbols,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def compute_falsifying_receipt(evidence_text: str) -> str:
    """Compute a deterministic sha256:<hex64> receipt hash of normalized failure evidence."""
    normalized = " ".join(str(evidence_text or "").replace("\r\n", "\n").split())
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _extract_file_globs(anchors: list[str], nodeids: list[str]) -> list[str]:
    globs: set[str] = set()
    for anchor in anchors:
        file_part = anchor.rsplit(":", 1)[0].replace("\\", "/").strip()
        if file_part:
            globs.add(file_part)
    for nodeid in nodeids:
        file_part = nodeid.split("::", 1)[0].replace("\\", "/").strip()
        if file_part:
            globs.add(file_part)
    return sorted(globs)


def _extract_symbols(failure_class: str, nodeids: list[str], evidence_snippet: str) -> list[str]:
    symbols: set[str] = set()
    if failure_class and failure_class != "unknown":
        symbols.add(failure_class)
    for nodeid in nodeids:
        parts = nodeid.split("::")
        for part in parts[1:]:
            base = part.split("[", 1)[0].strip()
            if base:
                symbols.add(base)
    for m in _ERROR_LINE_RE.finditer(evidence_snippet):
        err_head = m.group(1).split(":", 1)[0].strip()
        if err_head:
            symbols.add(err_head)
    for tok in _SYMBOL_TOKEN_RE.findall(evidence_snippet):
        if tok.endswith(("Error", "Exception")):
            symbols.add(tok)
    return sorted(symbols)[:20]


def _extract_error_lines(text: str, limit: int = 20) -> list[str]:
    """Extract exact deterministic error/E-lines from CI logs."""
    lines: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        m = _E_LINE_RE.match(raw_line) or _ERROR_LINE_RE.match(raw_line)
        if not m:
            continue
        cleaned = m.group(1).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            lines.append(cleaned)
            if len(lines) >= limit:
                break
    return lines


def _extract_s0_facts(raw_text: str, *, check_name: str = "") -> dict[str, Any]:
    """Gear 0: extract exact deterministic CI failure facts with zero semantic regexes."""
    searchable = _prepare_searchable_text(raw_text)
    anchors = extract_anchors(searchable)
    pytest_info = parse_pytest_failures(searchable)
    nodeids = list(pytest_info["nodeids"])
    error_lines = _extract_error_lines(searchable)
    file_globs = _extract_file_globs(anchors, nodeids)
    evidence_snippet = (
        error_lines[0][:240]
        if error_lines
        else (
            pytest_info["failures"][0]["summary"][:240]
            if pytest_info["failures"] and pytest_info["failures"][0].get("summary")
            else (" ".join(searchable.strip().split())[:240] if searchable.strip() else "")
        )
    )
    symptom_source = evidence_snippet or (nodeids[0] if nodeids else (check_name or "unknown"))
    fingerprint = compute_fingerprint(
        symptom_source,
        file_globs=file_globs,
        tools=["ci_check"],
        symbols=nodeids[:5],
        source="ci_failure_s0",
    )
    return {
        "check_name": str(check_name or "").strip(),
        "anchors": anchors,
        "nodeids": nodeids,
        "failures": pytest_info["failures"],
        "failure_count": pytest_info["failure_count"],
        "error_lines": error_lines,
        "file_globs": file_globs,
        "evidence_snippet": evidence_snippet,
        "fingerprint": fingerprint,
        "raw_excerpt": searchable[:8000],
    }


def _build_trigger_matcher(
    failure_class: str,
    verification_command: str,
    file_globs: list[str],
    symbols: list[str],
) -> dict[str, Any]:
    if failure_class == "lint_hygiene":
        command_regex = r"\b(?:ruff|flake8|mypy|eslint|black|isort)\b"
    elif verification_command.startswith("pytest"):
        command_regex = r"\bpytest\b"
    else:
        command_regex = r"\b(?:pytest|ruff|python)\b"
    return {
        "tools": ["run_command"],
        "command_regex": command_regex,
        "file_globs": sorted(set(file_globs)),
        "symbols": sorted(set(symbols)),
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        for attempt in range(5):
            try:
                os.replace(tmp_name, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl_line(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for attempt in range(5):
        fd = -1
        try:
            fd = os.open(str(path), flags, 0o644)
            view = memoryview(line_bytes)
            written = 0
            while written < len(line_bytes):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(f"Short write appending to {path}")
                written += n
            try:
                os.fsync(fd)
            except OSError:
                pass
            return
        except PermissionError:
            if attempt >= 4:
                raise
            time.sleep(0.02 * (attempt + 1))
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _load_graveyard_records_stdlib(gy_path: Path) -> list[dict[str, Any]]:
    if not gy_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for raw_line in gy_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _materialize_graveyard_v2_stdlib(gy_path: Path) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for rec in _load_graveyard_records_stdlib(gy_path):
        event = str(rec.get("event") or "").strip().lower()
        rec_scar_id = str(rec.get("scar_id") or rec.get("id") or "").strip()

        if event == "hit":
            target = by_id.get(rec_scar_id)
            if target is not None:
                raw_hits = rec.get("hit_count")
                if isinstance(raw_hits, int) and not isinstance(raw_hits, bool):
                    target["hit_count"] = max(int(target.get("hit_count", 1)), raw_hits)
                else:
                    target["hit_count"] = int(target.get("hit_count", 1)) + 1
                if rec.get("antibody_state"):
                    target["antibody_state"] = str(rec["antibody_state"])
                if rec.get("last_seen_utc"):
                    target["last_seen_utc"] = str(rec["last_seen_utc"])
                if rec.get("falsifying_receipt"):
                    target["falsifying_receipt"] = rec["falsifying_receipt"]
            continue

        if event == "supersede":
            target_id = str(rec.get("target_id") or rec_scar_id).strip()
            target = by_id.get(target_id)
            if target is not None:
                target["superseded_by"] = str(rec.get("superseded_by") or "").strip() or None
                target["valid_to"] = str(rec.get("invalid_at") or rec.get("valid_to") or "").strip() or None
                target["antibody_state"] = "superseded"
            continue

        if event == "quarantine":
            target_id = str(rec.get("target_id") or rec_scar_id).strip()
            target = by_id.get(target_id)
            if target is not None:
                target["quarantined"] = True
                target["antibody_state"] = "quarantined"
            continue

        if not rec_scar_id:
            continue
        scar = dict(rec)
        scar.setdefault("scar_id", rec_scar_id)
        scar.setdefault("hit_count", 1)
        if rec_scar_id not in by_id:
            order.append(rec_scar_id)
        by_id[rec_scar_id] = scar

    return [by_id[sid] for sid in order]


def _compile_graveyard_index_stdlib(gy_path: Path, index_path: Path) -> dict[str, Any]:
    scars = _materialize_graveyard_v2_stdlib(gy_path)
    active: list[dict[str, Any]] = []
    for scar in scars:
        if str(scar.get("antibody_state") or "").strip().lower() != "active":
            continue
        if scar.get("quarantined") is True:
            continue
        if scar.get("superseded_by"):
            continue
        active.append(scar)
        if len(active) >= MAX_ACTIVE_SCARS_CAP:
            break

    by_tool: dict[str, list[str]] = {}
    by_glob_prefix: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}
    regex_candidates: list[dict[str, Any]] = []

    def _add_map(mapping: dict[str, list[str]], key: str, sid: str) -> None:
        if not key:
            return
        bucket = mapping.setdefault(key, [])
        if sid not in bucket:
            bucket.append(sid)

    for scar in active:
        sid = str(scar.get("scar_id") or scar.get("id") or "").strip()
        if not sid:
            continue
        matcher = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        for tool in matcher.get("tools") or []:
            _add_map(by_tool, str(tool).strip(), sid)
        for glob in matcher.get("file_globs") or scar.get("owned_globs") or []:
            norm = str(glob).replace("\\", "/").strip()
            if norm:
                prefix = norm.split("/", 1)[0]
                _add_map(by_glob_prefix, prefix, sid)
        symptom = str(scar.get("symptom_pattern") or scar.get("summary") or "").lower()
        for tok in _INDEX_TOKEN_RE.findall(symptom)[:20]:
            _add_map(by_token, tok, sid)
        for sym in matcher.get("symbols") or []:
            _add_map(by_token, str(sym).lower(), sid)
        cmd_re = str(matcher.get("command_regex") or "").strip()
        if cmd_re:
            regex_candidates.append(
                {
                    "scar_id": sid,
                    "command_regex": cmd_re,
                    "symptom_pattern": str(scar.get("symptom_pattern") or scar.get("summary") or ""),
                }
            )

    index_obj: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "built_utc": _utc_now_iso(),
        "active_count": len(active),
        "max_active_cap": MAX_ACTIVE_SCARS_CAP,
        "scars": active,
        "by_tool": {k: sorted(v) for k, v in sorted(by_tool.items())},
        "by_glob_prefix": {k: sorted(v) for k, v in sorted(by_glob_prefix.items())},
        "by_token": {k: sorted(v) for k, v in sorted(by_token.items())},
        "regex_candidates": regex_candidates,
    }
    _atomic_write_json(index_path, index_obj)
    return index_obj


def ingest_failure_to_graveyard(
    result: dict[str, Any],
    raw_text: str,
    repo_root: str | Path,
) -> dict[str, Any]:
    """Ingest a classified CI failure into `.ops/graveyard.jsonl` v2.0 and compile the scar index."""
    root = Path(repo_root).resolve()
    gy_path = root / GRAVEYARD_JSONL_RELPATH
    index_path = root / GRAVEYARD_INDEX_RELPATH

    parsed_failures = parse_pytest_failures(raw_text)
    nodeids: list[str] = parsed_failures["nodeids"]
    failure_count: int = parsed_failures["failure_count"]

    failure_class = str(result.get("failure_class") or "unknown")
    severity = SEVERITY_BY_FAILURE_CLASS.get(failure_class, "P2")
    anchors = [str(a) for a in (result.get("anchors") or []) if str(a).strip()]
    evidence_snippet = str(result.get("evidence_snippet") or "").strip()
    reason = str(result.get("reason") or f"CI failure class: {failure_class}").strip()
    verification_command = str(result.get("verification_command") or "pytest").strip()

    file_globs = _extract_file_globs(anchors, nodeids)
    tools = ["run_command"]
    symbols = _extract_symbols(failure_class, nodeids, evidence_snippet)

    symptom_source = evidence_snippet or (nodeids[0] if nodeids else failure_class)
    symptom_pattern = _normalize_symptom_text(symptom_source, max_len=240)
    fingerprint = compute_fingerprint(
        symptom_pattern,
        file_globs=file_globs,
        tools=tools,
        symbols=symbols,
        source="ci_failure",
    )
    digest = fingerprint.split(":", 1)[1]
    scar_id = f"scar-{digest[:12]}"

    evidence_excerpt = "\n".join(
        part
        for part in (
            evidence_snippet,
            " ".join(nodeids),
            raw_text[:2000],
        )
        if part
    )
    falsifying_receipt = compute_falsifying_receipt(evidence_excerpt)
    trigger_matcher = _build_trigger_matcher(failure_class, verification_command, file_globs, symbols)
    antibody_advice = f"Check {failure_class}: run `{verification_command}` and verify root cause."[:MAX_ADVICE_CHARS]
    now_iso = _utc_now_iso()

    gg = _load_graveyard_graph_module()
    gg_compile = getattr(gg, "compile_graveyard_index", None) if gg is not None else None
    gg_record = getattr(gg, "record_graveyard_scar", None) if gg is not None else None
    index_compiled = False
    hit_count = 1
    antibody_state = "active" if severity in ("P0", "P1") else "candidate"

    with _GRAVEYARD_LOCK:
        existing = _materialize_graveyard_v2_stdlib(gy_path)
        matched_scar: dict[str, Any] | None = None
        for scar in existing:
            if (
                str(scar.get("fingerprint") or "") == fingerprint
                or str(scar.get("scar_id") or scar.get("id") or "") == scar_id
            ):
                matched_scar = scar
                break

        if matched_scar is not None:
            scar_id = str(matched_scar.get("scar_id") or matched_scar.get("id") or scar_id)
            prev_hits = int(matched_scar.get("hit_count") or 1)
            hit_count = prev_hits + 1
            prev_sev = str(matched_scar.get("severity") or severity)
            antibody_state = "active" if (hit_count >= 2 or prev_sev in ("P0", "P1")) else "candidate"
            hit_event: dict[str, Any] = {
                "schema_version": GRAVEYARD_SCHEMA_VERSION,
                "event": "hit",
                "scar_id": scar_id,
                "target_id": scar_id,
                "fingerprint": fingerprint,
                "hit_count": hit_count,
                "antibody_state": antibody_state,
                "falsifying_receipt": falsifying_receipt,
                "last_seen_utc": now_iso,
                "created_utc": now_iso,
            }
            _append_jsonl_line(gy_path, hit_event)
        else:
            wrote_via_gg = False
            if callable(gg_record):
                try:
                    sig = inspect.signature(gg_record)
                    params = set(sig.parameters)
                    if {"fingerprint", "trigger_matcher", "severity", "antibody_state"} <= params:
                        rec = gg_record(
                            root,
                            summary=symptom_pattern,
                            trust_tier="receipt_verified",
                            falsifying_receipt=falsifying_receipt,
                            owned_globs=file_globs,
                            tags=[failure_class, "ci_failure"],
                            scar_id=scar_id,
                            fingerprint=fingerprint,
                            source="ci_failure",
                            antibody_state=antibody_state,
                            severity=severity,
                            symptom_pattern=symptom_pattern,
                            trigger_matcher=trigger_matcher,
                            antibody_advice=antibody_advice,
                            reason=reason,
                            hit_count=1,
                        )
                        if isinstance(rec, dict):
                            scar_id = str(rec.get("scar_id") or rec.get("id") or scar_id)
                            fingerprint = str(rec.get("fingerprint") or fingerprint)
                            antibody_state = str(rec.get("antibody_state") or antibody_state)
                            wrote_via_gg = True
                except Exception:
                    wrote_via_gg = False

            if not wrote_via_gg:
                scar_record: dict[str, Any] = {
                    "schema_version": GRAVEYARD_SCHEMA_VERSION,
                    "id": scar_id,
                    "scar_id": scar_id,
                    "fingerprint": fingerprint,
                    "source": "ci_failure",
                    "antibody_state": antibody_state,
                    "severity": severity,
                    "symptom_pattern": symptom_pattern,
                    "summary": symptom_pattern,
                    "trigger_matcher": trigger_matcher,
                    "owned_globs": file_globs,
                    "tags": [failure_class, "ci_failure"],
                    "antibody_advice": antibody_advice,
                    "repro_test_path": None,
                    "valid_from": now_iso,
                    "valid_to": None,
                    "superseded_by": None,
                    "expiry_condition": f"resolved_in_ci:{failure_class}",
                    "reason": reason,
                    "hit_count": 1,
                    "prevented_count": 0,
                    "last_seen_utc": now_iso,
                    "trust_tier": "receipt_verified",
                    "receipt_verified": True,
                    "falsifying_receipt": falsifying_receipt,
                    "quarantined": False,
                    "created_utc": now_iso,
                }
                _append_jsonl_line(gy_path, scar_record)

        if callable(gg_compile):
            try:
                gg_compile(root)
                if index_path.is_file():
                    idx_data = json.loads(index_path.read_text(encoding="utf-8"))
                    idx_ids = {
                        str(s.get("scar_id") or s.get("id") or "")
                        for s in (idx_data.get("scars") or [])
                    }
                    if antibody_state == "active" and scar_id not in idx_ids:
                        index_compiled = False
                    else:
                        index_compiled = True
            except Exception:
                index_compiled = False
        if not index_compiled:
            _compile_graveyard_index_stdlib(gy_path, index_path)
            index_compiled = True

    return {
        "scar_id": scar_id,
        "fingerprint": fingerprint,
        "falsifying_receipt": falsifying_receipt,
        "hit_count": hit_count,
        "antibody_state": antibody_state,
        "index_compiled": index_compiled,
        "graveyard_path": str(gy_path),
        "index_path": str(index_path),
        "nodeids": nodeids,
        "failure_count": failure_count,
    }


def _build_verification_command(failure_class: str, anchors: list[str]) -> str:
    if failure_class == "lint_hygiene":
        for anchor in anchors:
            file_path = anchor.rsplit(":", 1)[0]
            if file_path.endswith(".py"):
                return f"ruff check {file_path}"
        return "ruff check ."

    for anchor in anchors:
        file_path = anchor.rsplit(":", 1)[0]
        if _TEST_ANCHOR_RE.search(file_path):
            return f"pytest {file_path}"

    return "pytest"


def _build_sniper_brief(
    failure_class: str,
    reason: str,
    anchors: list[str],
    verification_command: str,
) -> dict[str, Any]:
    title = f"CI triage: {failure_class}"
    slot = f"sniper_{failure_class}"
    brief_file = f".ops/shifts/{slot}/brief.md"
    sniper_files: list[str] = []
    for anchor in anchors:
        file_path = anchor.rsplit(":", 1)[0]
        if file_path and file_path not in sniper_files:
            sniper_files.append(file_path)
        if len(sniper_files) >= 3:
            break
    if not sniper_files:
        sniper_files = ["<target-file>"]
    sniper_file_flags = " ".join(f'--sniper-file "{p}"' for p in sniper_files)
    launch_command = (
        f'fractalpus bus launch-sniper --slot "{slot}" --title "{title}" '
        f'--brief-file "{brief_file}" {sniper_file_flags}'
    )
    instructions = (
        f"{reason} Focus on the extracted anchors, apply the smallest root-cause fix, "
        f"and run `{verification_command}` before pushing."
    )
    return {
        "title": title,
        "slot": slot,
        "brief_file": brief_file,
        "sniper_files": sniper_files,
        "failure_class": failure_class,
        "anchors": anchors,
        "verification_command": verification_command,
        "launch_command": launch_command,
        "instructions": instructions,
    }


def _copy_cure_template(family_id: str) -> dict[str, Any]:
    raw = FAILURE_FAMILY_CATALOG.get(family_id, FAILURE_FAMILY_CATALOG["unknown"])
    return {
        "offending_gap": str(raw["offending_gap"]),
        "recommended_permanent_fix": str(raw["recommended_permanent_fix"]),
        "target_files": list(raw["target_files"]),
    }


# ---------------------------------------------------------------------------
# Gear 1 (S1): Hosted Jev calibrated CI failure-family classifier
# ---------------------------------------------------------------------------


def _default_s1_jev_client(s0_facts: Mapping[str, Any]) -> Mapping[str, Any]:
    """Live hosted Jev S1 classification via ``fractalpus.jev_adapter.ask_pack``."""
    from fractalpus import jev_adapter as _ja

    model_slug = _resolve_jev_model()
    family_criteria: dict[str, str] = {
        "oss_shield_hit": "OSS-Shield, PI-001, policy, or secret-scan violation.",
        "bare_scripts_import": "Unguarded top-level `from scripts` / `import scripts` import failure.",
        "sys_path_mutation": "Forbidden sys.path.insert/append mutation or leakage.",
        "missing_wheel_package": "Runtime module/package missing from built wheel under PYTHONPATH=\"\".",
        "stale_worktree_lock": "Stale git index.lock, worktree lock contention, or TrainLockHeldError.",
        "lint_hygiene": "Ruff/flake8/mypy/hygiene/anti-theater/stub-audit static check failure.",
        "timeout_flake": "Timeout, deadline exceeded, connection reset, or transient flake.",
        "test_regression": "Pytest test assertion failure or runtime regression.",
        "module_not_found": "Generic ModuleNotFoundError / ImportError not specific to bare scripts or wheel packaging.",
        "unknown": "Insufficient evidence or unrecognized CI failure.",
    }
    class_criteria: dict[str, str] = {
        "oss_shield_pi001": "OSS-Shield / PI-001 / secret-scan policy failure.",
        "module_not_found": "Missing Python module or import failure.",
        "sys_path_mutation": "sys.path mutation or leakage failure.",
        "lint_hygiene": "Lint, formatting, typing, or repository hygiene failure.",
        "timeout_flake": "Timeout, connection reset, or flaky execution symptom.",
        "test_regression": "Test assertion or pytest failure regression.",
        "unknown": "Insufficient evidence or unrecognized failure class.",
    }
    questions = [
        {
            "id": "family_id",
            "type": "choice",
            "instructions": (
                "Classify this CI failure into the single most accurate friction family "
                "using the structured S0 facts, check name, anchors, error lines, and raw log excerpt."
            ),
            "criteria": family_criteria,
        },
        {
            "id": "failure_class",
            "type": "choice",
            "instructions": "Classify this CI failure into the single most accurate legacy failure_class.",
            "criteria": class_criteria,
        },
        {
            "id": "confidence_score",
            "type": "score",
            "instructions": "Rate confidence in the classification from 0 (no evidence) to 4 (certain).",
            "criteria": [
                "0: No actionable evidence; guess only.",
                "1: Weak signal or ambiguous log.",
                "2: Moderate signal pointing to a likely family.",
                "3: Strong signal matching a clear failure signature.",
                "4: Unambiguous, direct error evidence for this family.",
            ],
        },
    ]
    decision = _ja.ask_pack(
        dict(s0_facts),
        questions,
        model=model_slug,
        caller_scope="scripts.ci_failure_triage",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None)
        suffix = f":{detail}" if detail else ""
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}{suffix}")
    raw_answer_envelope = getattr(decision, "answer", None)
    if not isinstance(raw_answer_envelope, Mapping):
        raise RuntimeError("jev_s1_unstructured_answer")

    # Unwrap hosted jev-1.16.0 ask_pack envelope: {"model": ..., "answers": {qid: {...}}, "usage": ...}
    answers = (
        raw_answer_envelope["answers"]
        if isinstance(raw_answer_envelope.get("answers"), Mapping)
        else raw_answer_envelope
    )

    def _unwrap_choice(entry: Any) -> tuple[str, float | None]:
        if isinstance(entry, Mapping):
            val = entry.get("choice") or entry.get("value") or entry.get("label") or entry.get("selected")
            conf_raw = entry.get("confidence")
            conf_val = float(conf_raw) if isinstance(conf_raw, (int, float)) else None
            return str(val or "").strip(), conf_val
        return str(entry or "").strip(), None

    def _unwrap_score(entry: Any) -> float | None:
        if isinstance(entry, Mapping):
            raw = entry.get("score")
            if raw is None:
                raw = entry.get("value")
            if isinstance(raw, (int, float)):
                return float(raw)
            return None
        if isinstance(entry, (int, float)):
            return float(entry)
        return None

    family_id, fam_conf = _unwrap_choice(answers.get("family_id"))
    if family_id not in FAILURE_FAMILY_CATALOG:
        family_id = "unknown"

    failure_class, cls_conf = _unwrap_choice(answers.get("failure_class"))
    if failure_class not in FAILURE_CLASSES:
        failure_class = _FAMILY_TO_LEGACY_CLASS.get(family_id, "unknown")

    raw_score = _unwrap_score(answers.get("confidence_score"))
    raw_conf = fam_conf if fam_conf is not None else cls_conf
    if raw_conf is None:
        raw_conf = getattr(decision, "confidence", None)
    if raw_conf is not None:
        confidence = float(raw_conf)
    elif raw_score is not None:
        confidence = max(0.0, min(1.0, raw_score / 4.0))
    else:
        confidence = 0.80

    return {
        "family_id": family_id,
        "failure_class": failure_class,
        "confidence": round(confidence, 4),
        "reason": f"Classified by hosted Jev S1 ({model_slug}) as family `{family_id}` / class `{failure_class}`.",
        "jev_call_id": getattr(decision, "call_id", None),
        "jev_model": getattr(decision, "answered_model", model_slug) or model_slug,
    }


# ---------------------------------------------------------------------------
# Gear 2 (S2): Architectural context + path-jailed read-only tools + shim
# ---------------------------------------------------------------------------


def _is_forbidden_readonly_path(rel_posix: str) -> bool:
    low = rel_posix.lower().replace("\\", "/")
    parts = [p for p in low.split("/") if p]
    if any(p == "env" or p.startswith(".env") for p in parts):
        return True
    if any(part in _SKIP_DIRS for part in parts):
        return True
    return any(tok in low for tok in _FORBIDDEN_PATH_TOKENS)


def _safe_resolve_under_root(repo_root: Path, raw_path: str) -> Path | None:
    if not raw_path or "\x00" in raw_path:
        return None
    root = repo_root.resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
        rel = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    if _is_forbidden_readonly_path(rel):
        return None
    return resolved


def _safe_git_log(repo_root: Path, *, rel_path: str | None = None, limit: int = 8) -> str:
    n = max(1, int(limit or 8))
    cmd = ["git", "log", f"-n{n}", "--oneline"]
    if rel_path:
        cmd.extend(["--", rel_path])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:
        return f"error: git log failed: {exc}"
    if proc.returncode != 0:
        return f"error: git log exited {proc.returncode}: {proc.stderr.strip()}"
    return proc.stdout.strip() or "(no git history)"


def _run_readonly_s2_tool(
    repo_root: Path,
    tool_name: str,
    args: Mapping[str, Any] | None = None,
) -> str:
    """Execute a strictly path-jailed read-only exploration tool for System-2."""
    root = Path(repo_root).resolve()
    params = dict(args or {})
    name = str(tool_name or "").strip().lower()

    if name == "read_file":
        raw_path = str(params.get("path") or "").strip()
        resolved = _safe_resolve_under_root(root, raw_path)
        if resolved is None:
            return f"error: forbidden or invalid path {raw_path!r}"
        if not resolved.is_file():
            return f"error: file not found {raw_path!r}"
        try:
            lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"error: could not read {raw_path!r}: {exc}"
        start = params.get("start_line")
        end = params.get("end_line")
        if start is not None or end is not None:
            s_idx = max(0, int(start or 1) - 1)
            e_idx = int(end) if end is not None else len(lines)
            lines = lines[s_idx:e_idx]
        return "\n".join(lines)

    if name == "list_files":
        raw_prefix = str(params.get("path_prefix") or ".").strip() or "."
        resolved = _safe_resolve_under_root(root, raw_prefix)
        if resolved is None:
            return f"error: forbidden or invalid path {raw_prefix!r}"
        if not resolved.is_dir():
            return f"error: directory not found {raw_prefix!r}"
        entries: list[str] = []
        for dirpath, dirnames, filenames in os.walk(resolved):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                try:
                    rel = full.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _is_forbidden_readonly_path(rel):
                    continue
                entries.append(rel)
                if len(entries) >= 200:
                    return "\n".join(entries) + "\n... (truncated at 200 entries)"
        return "\n".join(entries) or "(empty)"

    if name == "search_code":
        query = str(params.get("query") or "").strip()
        if not query:
            return "error: empty search query"
        prefix = str(params.get("path_prefix") or "").strip()
        roots = [root / prefix] if prefix else [root / "fractalpus", root / "scripts", root / "tests"]
        matches: list[str] = []
        for base in roots:
            if not base.exists():
                continue
            resolved_base = _safe_resolve_under_root(root, str(base))
            if resolved_base is None:
                continue
            walk_paths = (
                [resolved_base]
                if resolved_base.is_file()
                else [
                    Path(dp) / fn
                    for dp, dns, fns in os.walk(resolved_base)
                    if not dns.__setitem__(slice(None), sorted(d for d in dns if d not in _SKIP_DIRS))
                    for fn in sorted(fns)
                    if fn.endswith((".py", ".json", ".toml", ".md"))
                ]
            )
            for fpath in walk_paths:
                try:
                    rel = fpath.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _is_forbidden_readonly_path(rel):
                    continue
                try:
                    for lineno, line in enumerate(
                        fpath.read_text(encoding="utf-8", errors="replace").splitlines(),
                        start=1,
                    ):
                        if query in line:
                            matches.append(f"{rel}:{lineno}: {line.strip()[:200]}")
                            if len(matches) >= 60:
                                return "\n".join(matches)
                except OSError:
                    continue
        return "\n".join(matches) or "(no matches)"

    if name == "git_log":
        raw_path = str(params.get("path") or "").strip()
        rel_path: str | None = None
        if raw_path:
            resolved = _safe_resolve_under_root(root, raw_path)
            if resolved is None:
                return f"error: forbidden or invalid path {raw_path!r}"
            rel_path = resolved.relative_to(root).as_posix()
        limit = int(params.get("limit") or 8)
        return _safe_git_log(root, rel_path=rel_path, limit=limit)

    return f"error: unknown tool {tool_name!r}"


def _collect_architectural_context(
    repo_root: Path,
    s0_facts: Mapping[str, Any],
    s1_verdict: Mapping[str, Any],
) -> dict[str, Any]:
    """Gather rich cross-file architectural neighborhood context for S2."""
    root = Path(repo_root).resolve()
    context_files: list[str] = []
    anchor_sources: list[dict[str, Any]] = []
    seen_files: set[str] = set()

    for rel in list(s0_facts.get("file_globs") or [])[:6]:
        resolved = _safe_resolve_under_root(root, str(rel))
        if resolved is None or not resolved.is_file():
            continue
        norm_rel = resolved.relative_to(root).as_posix()
        if norm_rel in seen_files:
            continue
        seen_files.add(norm_rel)
        try:
            src = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        anchor_sources.append(
            {
                "path": norm_rel,
                "source": src,
                "total_chars": len(src),
            }
        )
        context_files.append(norm_rel)

    # Key config & SmartScript metadata
    configs: list[dict[str, Any]] = []
    for cfg_rel in ("pyproject.toml", SMARTSCRIPT_RELPATH.as_posix()):
        resolved = _safe_resolve_under_root(root, cfg_rel)
        if resolved is None or not resolved.is_file():
            continue
        norm_rel = resolved.relative_to(root).as_posix()
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        configs.append({"path": norm_rel, "content": text})
        if norm_rel not in context_files:
            context_files.append(norm_rel)

    # Recent repository git history
    git_history = _safe_git_log(root, limit=8)

    # Callers referencing the failing anchor file stems
    callers: list[dict[str, Any]] = []
    for item in anchor_sources[:3]:
        stem = Path(item["path"]).stem
        if not stem or stem.startswith("test_"):
            continue
        hits = _run_readonly_s2_tool(root, "search_code", {"query": stem})
        if hits and not hits.startswith(("error:", "(no matches)")):
            callers.append({"symbol": stem, "hits": hits.splitlines()[:15]})

    payload: dict[str, Any] = {
        "s0_facts": dict(s0_facts),
        "s1_verdict": dict(s1_verdict),
        "anchor_sources": anchor_sources,
        "callers": callers,
        "configs": configs,
        "git_history": git_history,
        "available_tools": list(_S2_TOOL_MANIFEST),
    }
    payload["context_chars"] = len(json.dumps(payload, ensure_ascii=False, default=str))
    payload["context_files"] = context_files
    return payload


def _try_run_smartscript_agentic_engine(
    task: Mapping[str, Any],
    repo_root: Path,
    context: Mapping[str, Any],
    *,
    system_prompt: str,
    model: str,
    max_exploration_turns: int,
) -> Mapping[str, Any] | None:
    """Delegate to canonical ``SmartScriptAgenticEngine`` when importable on ``main``."""
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
    except ImportError:
        return None

    engine = SmartScriptAgenticEngine(
        repo_root=repo_root,
        default_model=model,
        agent_id="ci_failure_triage",
        max_exploration_turns=max_exploration_turns,
    )
    raw = engine.run(
        task=dict(task),
        context=dict(context),
        system_prompt=system_prompt,
    )
    if not isinstance(raw, Mapping):
        return None

    parsed = raw.get("result") if isinstance(raw.get("result"), Mapping) else raw
    return {
        "root_cause_summary": str(parsed.get("root_cause_summary") or parsed.get("explanation") or ""),
        "fix_prescription": str(parsed.get("fix_prescription") or parsed.get("recommended_permanent_fix") or ""),
        "target_files": list(parsed.get("target_files") or []),
        "verification_command": str(parsed.get("verification_command") or ""),
        "confidence": float(parsed.get("confidence", 0.85) or 0.85),
        "openrouter_model": str(raw.get("model") or model),
        "s2_cache_hit": bool(raw.get("cache_hit", False)),
        "s2_context_chars": int(raw.get("context_chars", context.get("context_chars") or 0) or 0),
        "s2_context_files": list(raw.get("context_files") or context.get("context_files") or []),
        "s2_tool_calls": list(raw.get("tool_calls") or []),
        "s2_exploration_turns": int(raw.get("exploration_turns", 1) or 1),
    }


def _default_s2_openrouter_client(
    s0_facts: Mapping[str, Any],
    s1_verdict: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    max_exploration_turns: int | None = None,
) -> Mapping[str, Any]:
    """Live OpenRouter ``:floor`` S2 synthesis with full context and read-only tool loop."""
    from fractalpus.intel.openrouter_client import OpenRouterClient

    model_slug = _resolve_openrouter_floor_model()
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    arch_ctx = _collect_architectural_context(resolved_root, s0_facts, s1_verdict)
    s2_context_chars = int(arch_ctx.get("context_chars") or 0)
    s2_context_files = list(arch_ctx.get("context_files") or [])

    if max_exploration_turns is None:
        env_turns = os.environ.get("FRACTALPUS_S2_MAX_EXPLORATION_TURNS", "").strip()
        try:
            turn_budget = int(env_turns) if env_turns else 5
        except ValueError:
            turn_budget = 5
    else:
        turn_budget = int(max_exploration_turns)
    turn_budget = max(1, turn_budget)

    system_prompt = (
        "You are Fractalpus's 3-Gear CI Failure Triage Synthesizer. "
        "You receive S0 deterministic facts (nodeids, anchors, error lines, SHA-256 fingerprint), "
        "the calibrated S1 Jev failure-family classification, FULL cross-file architectural context "
        "(anchor source files, callers, configs, git history), and read-only exploration tools "
        "(read_file, search_code, list_files, git_log). "
        "Respond with strict JSON in ONE of two shapes:\n"
        '1) Explore more: {"action": "explore", "tool_requests": [{"tool": "<name>", "args": {...}}]}\n'
        '2) Final prescription: {"action": "final", "root_cause_summary": str, '
        '"fix_prescription": str, "target_files": [str], "verification_command": str, "confidence": 0..1}'
    )

    # Canonical path: delegate to SmartScriptAgenticEngine when available on main.
    canonical = _try_run_smartscript_agentic_engine(
        {"s0_facts": dict(s0_facts), "s1_verdict": dict(s1_verdict)},
        resolved_root,
        arch_ctx,
        system_prompt=system_prompt,
        model=model_slug,
        max_exploration_turns=turn_budget,
    )
    if canonical is not None:
        return canonical

    # Thin fallback adapter shim (used only until SmartScriptAgenticEngine lands on main).
    client = OpenRouterClient(
        default_model=model_slug,
        cache_enabled=True,
        auto_provider_routing=True,
        fail_open=False,
        agent_id="ci_failure_triage",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    history: list[dict[str, Any]] = [
        {"role": "initial_architectural_context", "content": arch_ctx},
    ]
    executed_tool_calls: list[dict[str, Any]] = []
    exploration_turns = 0
    any_cache_hit = False
    final_parsed: Mapping[str, Any] | None = None
    answered_model = model_slug

    for turn_idx in range(turn_budget):
        exploration_turns = turn_idx + 1
        is_final_turn = turn_idx + 1 >= turn_budget
        prompt_payload: dict[str, Any] = {
            "turn": exploration_turns,
            "max_exploration_turns": turn_budget,
            "history": history,
        }
        if is_final_turn:
            prompt_payload["final_turn_instruction"] = (
                "This is your FINAL turn. Do NOT request more tools. "
                'Respond ONLY with {"action": "final", "root_cause_summary": str, '
                '"fix_prescription": str, "target_files": [str], '
                '"verification_command": str, "confidence": 0..1}.'
            )
        resp = client.ask_json(
            json.dumps(prompt_payload, ensure_ascii=False, default=str),
            system=system_prompt,
            model=model_slug,
        )
        if not getattr(resp, "ok", False):
            raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
        if bool(getattr(resp, "cache_hit", False)):
            any_cache_hit = True
        answered_model = str(getattr(resp, "model", None) or model_slug)
        parsed = getattr(resp, "parsed_json", None)
        if not isinstance(parsed, Mapping):
            raise RuntimeError("openrouter_s2_invalid_response")

        action = str(parsed.get("action") or "final").strip().lower()
        tool_requests = parsed.get("tool_requests")
        if action == "explore" and isinstance(tool_requests, list) and tool_requests and not is_final_turn:
            turn_results: list[dict[str, Any]] = []
            for req in tool_requests:
                if not isinstance(req, Mapping):
                    continue
                t_name = str(req.get("tool") or "").strip()
                t_args = req.get("args") if isinstance(req.get("args"), Mapping) else {}
                output = _run_readonly_s2_tool(resolved_root, t_name, t_args)
                record = {"tool": t_name, "args": dict(t_args), "output_chars": len(output)}
                executed_tool_calls.append(record)
                turn_results.append({"tool": t_name, "args": dict(t_args), "output": output})
            history.append({"role": "tool_results", "turn": exploration_turns, "results": turn_results})
            continue

        if action == "explore" and is_final_turn:
            # One clean finalization pass when the model requested more exploration on its last turn.
            finalize_payload = {
                "final_only": True,
                "instruction": (
                    "Exploration budget ended. Synthesize your final answer NOW strictly as JSON: "
                    '{"action": "final", "root_cause_summary": str, "fix_prescription": str, '
                    '"target_files": [str], "verification_command": str, "confidence": 0..1}'
                ),
                "history": history,
            }
            fin_resp = client.ask_json(
                json.dumps(finalize_payload, ensure_ascii=False, default=str),
                system=system_prompt,
                model=model_slug,
            )
            if getattr(fin_resp, "ok", False) and isinstance(getattr(fin_resp, "parsed_json", None), Mapping):
                parsed = fin_resp.parsed_json
                if bool(getattr(fin_resp, "cache_hit", False)):
                    any_cache_hit = True
                answered_model = str(getattr(fin_resp, "model", None) or answered_model)

        final_parsed = parsed
        break

    if final_parsed is None:
        raise RuntimeError("openrouter_s2_no_final_response")

    return {
        "root_cause_summary": str(final_parsed.get("root_cause_summary") or final_parsed.get("explanation") or ""),
        "fix_prescription": str(final_parsed.get("fix_prescription") or final_parsed.get("recommended_permanent_fix") or ""),
        "target_files": [str(f) for f in (final_parsed.get("target_files") or []) if str(f).strip()],
        "verification_command": str(final_parsed.get("verification_command") or ""),
        "confidence": float(final_parsed.get("confidence", 0.85) or 0.85),
        "openrouter_model": answered_model,
        "s2_cache_hit": any_cache_hit,
        "s2_context_chars": s2_context_chars,
        "s2_context_files": s2_context_files,
        "s2_tool_calls": executed_tool_calls,
        "s2_exploration_turns": exploration_turns,
    }


# ---------------------------------------------------------------------------
# 3-Gear orchestrator
# ---------------------------------------------------------------------------


def _run_3gear_triage(
    raw_text: str,
    *,
    check_name: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute the 3-Gear CI failure triage DAG (S0 -> S1 -> S2 -> S0 report)."""
    effective_mode = "offline" if offline else str(mode or "auto").strip().lower()
    if effective_mode not in ("auto", "live", "offline"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'auto', 'live', or 'offline'.")

    s0_facts = _extract_s0_facts(raw_text, check_name=check_name)
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    s1_verdict: dict[str, Any] = {
        "family_id": "unknown",
        "failure_class": "unknown",
        "confidence": 0.0,
        "reason": "Offline S0-only mode: semantic classification skipped (no regex fallback).",
        "jev_call_id": None,
        "jev_model": None,
    }
    s2_synthesis: dict[str, Any] = {
        "root_cause_summary": "",
        "fix_prescription": "",
        "target_files": [],
        "verification_command": "",
        "confidence": 0.0,
        "openrouter_model": None,
        "s2_cache_hit": False,
        "s2_context_chars": 0,
        "s2_context_files": [],
        "s2_tool_calls": [],
        "s2_exploration_turns": 0,
    }

    s1_ok = False
    s2_ok = False
    errors: list[str] = []

    if effective_mode != "offline" or s1_classifier is not None:
        # Gear 1: Hosted Jev S1 classification
        fn_s1 = s1_classifier or _default_s1_jev_client
        try:
            raw_s1 = fn_s1(s0_facts)
            if isinstance(raw_s1, Mapping):
                fam = str(raw_s1.get("family_id") or "unknown").strip()
                if fam not in FAILURE_FAMILY_CATALOG:
                    fam = "unknown"
                fcls = str(raw_s1.get("failure_class") or "").strip()
                if fcls not in FAILURE_CLASSES:
                    fcls = _FAMILY_TO_LEGACY_CLASS.get(fam, "unknown")
                s1_verdict = {
                    "family_id": fam,
                    "failure_class": fcls,
                    "confidence": float(raw_s1.get("confidence", 0.80) or 0.80),
                    "reason": str(
                        raw_s1.get("reason")
                        or f"Classified as family `{fam}` / class `{fcls}` by S1."
                    ),
                    "jev_call_id": raw_s1.get("jev_call_id"),
                    "jev_model": raw_s1.get("jev_model"),
                }
                s1_ok = True
        except Exception as exc:
            if effective_mode == "live" and s1_classifier is None:
                raise
            errors.append(f"s1:{exc}")

    if effective_mode != "offline" or s2_synthesizer is not None:
        # Gear 2: OpenRouter :floor S2 synthesis with full context & tool loop
        fn_s2 = s2_synthesizer or _default_s2_openrouter_client
        try:
            try:
                raw_s2 = fn_s2(
                    s0_facts,
                    s1_verdict,
                    repo_root=resolved_root,
                    max_exploration_turns=max_exploration_turns,
                )
            except TypeError:
                raw_s2 = fn_s2(s0_facts, s1_verdict)
            if isinstance(raw_s2, Mapping):
                s2_synthesis = {
                    "root_cause_summary": str(raw_s2.get("root_cause_summary") or ""),
                    "fix_prescription": str(raw_s2.get("fix_prescription") or ""),
                    "target_files": list(raw_s2.get("target_files") or []),
                    "verification_command": str(raw_s2.get("verification_command") or ""),
                    "confidence": float(raw_s2.get("confidence", 0.0) or 0.0),
                    "openrouter_model": raw_s2.get("openrouter_model"),
                    "s2_cache_hit": bool(raw_s2.get("s2_cache_hit", False)),
                    "s2_context_chars": int(raw_s2.get("s2_context_chars", 0) or 0),
                    "s2_context_files": list(raw_s2.get("s2_context_files") or []),
                    "s2_tool_calls": list(raw_s2.get("s2_tool_calls") or []),
                    "s2_exploration_turns": int(raw_s2.get("s2_exploration_turns", 0) or 0),
                }
                s2_ok = True
        except Exception as exc:
            if effective_mode == "live" and s2_synthesizer is None:
                raise
            errors.append(f"s2:{exc}")

    if s1_ok and s2_ok:
        engine = "3gear_s0_s1_s2"
    elif s1_ok:
        engine = "2gear_s0_s1"
    elif s2_ok:
        engine = "2gear_s0_s2"
    elif effective_mode == "offline":
        engine = "s0_offline"
    else:
        engine = "s0_offline_no_keys"

    return {
        "engine": engine,
        "mode": effective_mode,
        "s0_facts": s0_facts,
        "s1_verdict": s1_verdict,
        "s2_synthesis": s2_synthesis,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Public API facades
# ---------------------------------------------------------------------------


def classify_failure(
    text: str,
    *,
    mode: str = "auto",
    offline: bool = False,
    check_name: str = "",
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure log or JSON report into a structured triage dict."""
    run = _run_3gear_triage(
        str(text or ""),
        check_name=check_name,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
    )
    s0 = run["s0_facts"]
    s1 = run["s1_verdict"]
    s2 = run["s2_synthesis"]

    failure_class = str(s1["failure_class"])
    anchors = list(s0["anchors"])
    reason = str(s2["root_cause_summary"] or s1["reason"])
    verification_command = (
        str(s2["verification_command"]).strip()
        or _build_verification_command(failure_class, anchors)
    )
    sniper_brief = _build_sniper_brief(
        failure_class=failure_class,
        reason=reason,
        anchors=anchors,
        verification_command=verification_command,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "engine": run["engine"],
        "smartscript_id": "ci_failure_triage",
        "failure_class": failure_class,
        "family_id": str(s1["family_id"]),
        "confidence": float(s1["confidence"]),
        "reason": reason,
        "matched_rule": f"{run['engine']}:{s1['family_id']}",
        "evidence_snippet": str(s0["evidence_snippet"]),
        "anchors": anchors,
        "nodeids": list(s0["nodeids"]),
        "error_lines": list(s0["error_lines"]),
        "fingerprint": str(s0["fingerprint"]),
        "verification_command": verification_command,
        "fix_prescription": str(s2["fix_prescription"]),
        "sniper_brief": sniper_brief,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
        "s2_cache_hit": bool(s2.get("s2_cache_hit", False)),
        "s2_exploration_turns": int(s2.get("s2_exploration_turns", 0) or 0),
        "s2_tool_calls": list(s2.get("s2_tool_calls") or []),
        "s2_context_chars": int(s2.get("s2_context_chars", 0) or 0),
        "s2_context_files": list(s2.get("s2_context_files") or []),
        "errors": list(run["errors"]),
    }


def _coerce_pr_number(value: Any) -> int | Any:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
        return stripped or None
    return value


def _parse_occurrence_timestamp(record: dict[str, Any]) -> float | None:
    for key in ("observed_utc", "timestamp_utc", "observed_ts"):
        raw = record.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            try:
                return float(text)
            except ValueError:
                pass
            try:
                iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
                dt = datetime.fromisoformat(iso_text)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def classify_failure_family(
    text: str,
    *,
    check_name: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure into a canonical friction family with cure template."""
    run = _run_3gear_triage(
        str(text or ""),
        check_name=str(check_name or "").strip(),
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
    )
    s0 = run["s0_facts"]
    s1 = run["s1_verdict"]
    s2 = run["s2_synthesis"]

    family_id = str(s1["family_id"])
    anchors = list(s0["anchors"])
    nodeids = list(s0["nodeids"])
    symptom = (
        str(s0["evidence_snippet"]).strip()
        or (nodeids[0] if nodeids else "")
        or str(check_name or "").strip()
        or family_id
    )
    fingerprint = compute_fingerprint(
        symptom,
        file_globs=_extract_file_globs(anchors, nodeids),
        tools=["ci_check"],
        symbols=[family_id, *nodeids[:5]],
        source="friction_family",
    )
    cure_template = _copy_cure_template(family_id)
    if s2.get("fix_prescription"):
        cure_template["recommended_permanent_fix"] = str(s2["fix_prescription"])
    if s2.get("target_files"):
        cure_template["target_files"] = list(s2["target_files"])

    return {
        "engine": run["engine"],
        "family_id": family_id,
        "confidence": float(s1["confidence"]),
        "check_name": str(check_name or "").strip(),
        "reason": str(s2["root_cause_summary"] or s1["reason"]),
        "anchors": anchors,
        "nodeids": nodeids,
        "fingerprint": fingerprint,
        "cure_template": cure_template,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
        "s2_cache_hit": bool(s2.get("s2_cache_hit", False)),
        "s2_exploration_turns": int(s2.get("s2_exploration_turns", 0) or 0),
        "s2_tool_calls": list(s2.get("s2_tool_calls") or []),
        "s2_context_chars": int(s2.get("s2_context_chars", 0) or 0),
        "s2_context_files": list(s2.get("s2_context_files") or []),
        "errors": list(run["errors"]),
    }


def _extract_failing_checks(pr_data: dict[str, Any]) -> list[dict[str, str]]:
    raw_rollup = pr_data.get("statusCheckRollup")
    if isinstance(raw_rollup, dict):
        raw_checks = raw_rollup.get("nodes") or []
    elif isinstance(raw_rollup, list):
        raw_checks = raw_rollup
    else:
        raw_checks = []

    failing: list[dict[str, str]] = []
    for entry in raw_checks:
        if not isinstance(entry, dict):
            continue
        conclusion_val = str(entry.get("conclusion") or "").strip().upper()
        state_val = str(entry.get("state") or "").strip().upper()
        status_val = str(entry.get("status") or "").strip().upper()
        if not (
            conclusion_val in _FAILING_CHECK_STATES
            or state_val in _FAILING_CHECK_STATES
            or status_val in _FAILING_CHECK_STATES
        ):
            continue
        name = str(entry.get("name") or entry.get("context") or entry.get("workflowName") or "").strip()
        outcome = conclusion_val or state_val or status_val
        url = str(entry.get("detailsUrl") or entry.get("targetUrl") or "").strip()
        title = str(entry.get("title") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        text_field = str(entry.get("text") or "").strip()
        failing.append(
            {
                "name": name,
                "conclusion": outcome,
                "url": url,
                "title": title,
                "summary": summary,
                "text": text_field,
            }
        )
    return failing


def triage_pr_failure(
    pr_data: dict[str, Any],
    *,
    failed_log_text: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Triage a failing PR payload and optional check log into a friction-family report."""
    pr_obj = pr_data if isinstance(pr_data, dict) else {}
    failing_checks = _extract_failing_checks(pr_obj)
    primary_check = failing_checks[0]["name"] if failing_checks else ""

    raw_pr_num = pr_obj.get("number")
    if raw_pr_num is None:
        raw_pr_num = pr_obj.get("pr_number")
    pr_number = _coerce_pr_number(raw_pr_num)

    head_sha = str(pr_obj.get("headRefOid") or pr_obj.get("head_sha") or "").strip()
    if not head_sha:
        commits = pr_obj.get("commits")
        if isinstance(commits, list) and commits:
            last_commit = commits[-1]
            if isinstance(last_commit, dict):
                head_sha = str(last_commit.get("oid") or last_commit.get("sha") or "").strip()

    branch = str(pr_obj.get("headRefName") or pr_obj.get("branch") or "").strip()

    combined_parts: list[str] = []
    if str(failed_log_text or "").strip():
        combined_parts.append(str(failed_log_text).strip())
    for chk in failing_checks:
        for field in ("title", "summary", "text", "name"):
            val = chk.get(field, "").strip()
            if val:
                combined_parts.append(val)
    combined_text = "\n".join(combined_parts)

    # Single 3-Gear execution shared by both family & legacy views.
    run = _run_3gear_triage(
        combined_text,
        check_name=primary_check,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
    )
    s0 = run["s0_facts"]
    s1 = run["s1_verdict"]
    s2 = run["s2_synthesis"]

    family_id = str(s1["family_id"])
    failure_class = str(s1["failure_class"])
    anchors = list(s0["anchors"])
    failed_nodeids = list(s0["nodeids"])

    raw_symptom = (
        str(s0["evidence_snippet"]).strip()
        or (failed_nodeids[0] if failed_nodeids else "")
        or primary_check
        or family_id
    )
    symptom = _normalize_symptom_text(raw_symptom, max_len=300)
    fingerprint = compute_fingerprint(
        symptom,
        file_globs=_extract_file_globs(anchors, failed_nodeids),
        tools=["ci_check"],
        symbols=[family_id, *failed_nodeids[:5]],
        source="friction_family",
    )

    cure_template = _copy_cure_template(family_id)
    if s2.get("fix_prescription"):
        cure_template["recommended_permanent_fix"] = str(s2["fix_prescription"])
    if s2.get("target_files"):
        cure_template["target_files"] = list(s2["target_files"])

    verify_cmd = str(s2.get("verification_command") or "").strip() or _build_verification_command(
        failure_class, anchors
    )
    perm_fix = str(cure_template.get("recommended_permanent_fix") or "").strip()
    remediation = f"{perm_fix} Verify with `{verify_cmd}`." if perm_fix else f"Verify with `{verify_cmd}`."

    reason = str(s2["root_cause_summary"] or s1["reason"])
    family_classification = {
        "engine": run["engine"],
        "family_id": family_id,
        "confidence": float(s1["confidence"]),
        "check_name": primary_check,
        "reason": reason,
        "anchors": anchors,
        "nodeids": failed_nodeids,
        "fingerprint": fingerprint,
        "cure_template": cure_template,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
    }
    legacy_classification = {
        "schema_version": SCHEMA_VERSION,
        "engine": run["engine"],
        "failure_class": failure_class,
        "confidence": float(s1["confidence"]),
        "reason": reason,
        "matched_rule": f"{run['engine']}:{family_id}",
        "evidence_snippet": str(s0["evidence_snippet"]),
        "anchors": anchors,
        "verification_command": verify_cmd,
        "sniper_brief": _build_sniper_brief(
            failure_class=failure_class,
            reason=reason,
            anchors=anchors,
            verification_command=verify_cmd,
        ),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "engine": run["engine"],
        "pr_number": pr_number,
        "head_sha": head_sha,
        "branch": branch,
        "family_id": family_id,
        "failure_class": failure_class,
        "confidence": float(s1["confidence"]),
        "reason": reason,
        "primary_check": primary_check,
        "failing_checks": failing_checks,
        "anchors": anchors,
        "failed_nodeids": failed_nodeids,
        "fingerprint": fingerprint,
        "root_cause_signature": f"{family_id}:{fingerprint}",
        "symptom": symptom,
        "remediation": remediation,
        "cure_template": cure_template,
        "family_classification": family_classification,
        "legacy_classification": legacy_classification,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
        "s2_cache_hit": bool(s2.get("s2_cache_hit", False)),
        "s2_exploration_turns": int(s2.get("s2_exploration_turns", 0) or 0),
        "s2_tool_calls": list(s2.get("s2_tool_calls") or []),
        "s2_context_chars": int(s2.get("s2_context_chars", 0) or 0),
        "s2_context_files": list(s2.get("s2_context_files") or []),
        "errors": list(run["errors"]),
    }


def record_friction_family_occurrence(
    repo_root: str | Path,
    occurrence: dict[str, Any],
) -> dict[str, Any]:
    """Append a deduplicated friction family occurrence to `.ops/friction_families.jsonl`."""
    path = Path(repo_root).resolve() / FRICTION_FAMILIES_RELPATH
    occ = occurrence if isinstance(occurrence, dict) else {}

    family_id = str(occ.get("family_id") or "unknown").strip() or "unknown"
    pr_number = _coerce_pr_number(occ.get("pr_number"))
    head_sha = str(occ.get("head_sha") or "").strip()
    branch = str(occ.get("branch") or "").strip()
    check_name = str(occ.get("check_name") or occ.get("primary_check") or "").strip()
    anchors = [str(a).strip() for a in (occ.get("anchors") or []) if str(a).strip()]
    symptom = str(occ.get("symptom") or "").strip()[:300]
    owner_cid = str(occ.get("owner_cid") or "").strip()
    observed_utc = str(occ.get("observed_utc") or _utc_now_iso()).strip()
    fingerprint = str(occ.get("fingerprint") or "").strip()
    default_key = f"{family_id}:{pr_number}:{head_sha}"
    occurrence_key = str(occ.get("occurrence_key") or default_key).strip() or default_key

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "family_id": family_id,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "branch": branch,
        "check_name": check_name,
        "anchors": anchors,
        "symptom": symptom,
        "owner_cid": owner_cid,
        "observed_utc": observed_utc,
        "fingerprint": fingerprint,
        "occurrence_key": occurrence_key,
    }

    with _FRICTION_FAMILIES_LOCK:
        for existing in _load_graveyard_records_stdlib(path):
            existing_family = str(existing.get("family_id") or "unknown").strip() or "unknown"
            existing_pr = _coerce_pr_number(existing.get("pr_number"))
            existing_sha = str(existing.get("head_sha") or "").strip()
            existing_default_key = f"{existing_family}:{existing_pr}:{existing_sha}"
            existing_key = str(existing.get("occurrence_key") or existing_default_key).strip()
            if existing_key == occurrence_key:
                return {
                    "recorded": False,
                    "deduplicated": True,
                    "occurrence_key": occurrence_key,
                    "record": existing,
                    "path": str(path),
                }

        _append_jsonl_line(path, record)

    return {
        "recorded": True,
        "deduplicated": False,
        "occurrence_key": occurrence_key,
        "record": record,
        "path": str(path),
    }


def synthesize_systemic_cure_proposals(
    repo_root: str | Path,
    *,
    min_occurrences: int = 2,
    window_hours: float = 24.0,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Aggregate recent friction family occurrences and emit systemic cure proposals."""
    path = Path(repo_root).resolve() / FRICTION_FAMILIES_RELPATH
    reference_ts = float(time.time() if now_ts is None else now_ts)
    cutoff_ts = reference_ts - (max(0.0, float(window_hours)) * 3600.0)
    threshold = max(1, int(min_occurrences))

    seen_keys: set[str] = set()
    by_family: dict[str, list[dict[str, Any]]] = {}

    for rec in _load_graveyard_records_stdlib(path):
        ts = _parse_occurrence_timestamp(rec)
        if ts is None or ts < cutoff_ts:
            continue
        family_id = str(rec.get("family_id") or "unknown").strip() or "unknown"
        pr_number = _coerce_pr_number(rec.get("pr_number"))
        head_sha = str(rec.get("head_sha") or "").strip()
        occ_key = str(rec.get("occurrence_key") or f"{family_id}:{pr_number}:{head_sha}").strip()
        if occ_key in seen_keys:
            continue
        seen_keys.add(occ_key)
        by_family.setdefault(family_id, []).append(rec)

    synthesized_utc = _utc_now_iso()
    proposals: list[dict[str, Any]] = []
    for family_id, occurrences in by_family.items():
        count = len(occurrences)
        if count < threshold:
            continue

        prs_set: set[Any] = set()
        branches_set: set[str] = set()
        checks_set: set[str] = set()
        anchors_list: list[str] = []
        anchors_seen: set[str] = set()

        for rec in occurrences:
            pr_val = _coerce_pr_number(rec.get("pr_number"))
            if pr_val is not None:
                prs_set.add(pr_val)
            branch_val = str(rec.get("branch") or "").strip()
            if branch_val:
                branches_set.add(branch_val)
            check_val = str(rec.get("check_name") or rec.get("primary_check") or "").strip()
            if check_val:
                checks_set.add(check_val)
            for raw_anchor in rec.get("anchors") or []:
                anchor = str(raw_anchor).strip()
                if anchor and anchor not in anchors_seen:
                    anchors_seen.add(anchor)
                    anchors_list.append(anchor)

        sorted_prs = sorted(prs_set, key=lambda x: (0, x) if isinstance(x, int) else (1, str(x)))
        template = _copy_cure_template(family_id)
        proposals.append(
            {
                "schema_version": SCHEMA_VERSION,
                "systemic_cure_needed": True,
                "family_id": family_id,
                "occurrence_count": count,
                "affected_prs": sorted_prs,
                "affected_branches": sorted(branches_set),
                "affected_checks": sorted(checks_set),
                "sample_anchors": anchors_list[:10],
                "offending_gap": template["offending_gap"],
                "recommended_permanent_fix": template["recommended_permanent_fix"],
                "target_files": list(template["target_files"]),
                "suggested_ticket_title": f"[Meta-RSI] Eradicate recurring failure family: {family_id} ({count} hits)",
                "synthesized_utc": synthesized_utc,
            }
        )

    proposals.sort(key=lambda item: (-int(item["occurrence_count"]), str(item["family_id"])))
    return proposals


def format_markdown(result: dict[str, Any]) -> str:
    """Format a triage result dictionary as a ready-to-launch Markdown sniper brief."""
    brief = result.get("sniper_brief", {})
    anchors = result.get("anchors") or []
    anchor_lines = "\n".join(f"- `{anchor}`" for anchor in anchors) if anchors else "- *(none detected)*"
    snippet = result.get("evidence_snippet") or "(empty)"
    launch_command = brief.get("launch_command", "fractalpus bus launch-sniper")
    prescription = str(result.get("fix_prescription") or "").strip()

    lines = [
        f"# {brief.get('title', 'CI Failure Triage')}",
        "",
        f"- **Engine:** `{result.get('engine', 'unknown')}`",
        f"- **Failure Class:** `{result.get('failure_class', 'unknown')}`",
        f"- **Family ID:** `{result.get('family_id', 'unknown')}`",
        f"- **Confidence:** `{result.get('confidence', 0.0):.2f}`",
        f"- **Matched Rule:** `{result.get('matched_rule', 'unknown')}`",
        f"- **Reason:** {result.get('reason', '')}",
        "",
        "## Anchors",
        anchor_lines,
        "",
        "## Evidence",
        "```text",
        snippet,
        "```",
    ]
    if prescription:
        lines.extend(["", "## S2 Fix Prescription", prescription])
    lines.extend(
        [
            "",
            "## Verification",
            "```bash",
            str(result.get("verification_command", "pytest")),
            "```",
            "",
            "## Launch Sniper",
            "```bash",
            launch_command,
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="3-Gear Composable CI failure triage (S0 facts -> S1 Jev -> S2 OpenRouter)."
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        help="Path to the CI failure log or JSON report.",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read CI failure input from standard input.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        dest="output_format",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--output",
        help="Optional path to write the rendered output.",
    )
    parser.add_argument(
        "--check-name",
        default="",
        help="Optional failing CI check name.",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "live", "offline"),
        default="auto",
        help="Triage mode: auto (default, live when keys present), live (fail if no keys), or offline (S0 only).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Shorthand for --mode offline (deterministic S0 facts only).",
    )
    parser.add_argument(
        "--max-exploration-turns",
        type=int,
        default=None,
        help="Optional max read-only exploration turns for S2 synthesis.",
    )
    parser.add_argument(
        "--ingest-graveyard",
        action="store_true",
        help="Ingest the classified failure into <repo-root>/.ops/graveyard.jsonl and compile the scar index.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root for architectural context and .ops/graveyard.jsonl (default: cwd).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.input_file and args.stdin:
        print("Error: specify either input_file or --stdin, not both.", file=sys.stderr)
        return 2

    if not args.input_file and not args.stdin:
        print("Error: provide an input_file or pass --stdin.", file=sys.stderr)
        return 2

    if args.stdin:
        raw_text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    else:
        path = Path(args.input_file)
        if not path.exists():
            print(f"Error: input file does not exist: {path}", file=sys.stderr)
            return 2
        raw_text = path.read_text(encoding="utf-8", errors="replace")

    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    result = classify_failure(
        raw_text,
        mode=args.mode,
        offline=args.offline,
        check_name=args.check_name,
        repo_root=repo_root,
        max_exploration_turns=args.max_exploration_turns,
    )
    if args.ingest_graveyard:
        ingestion = ingest_failure_to_graveyard(result, raw_text, repo_root)
        result["ingestion"] = ingestion

    if args.output_format == "markdown":
        rendered = format_markdown(result)
    else:
        rendered = json.dumps(result, indent=2) + "\n"

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
