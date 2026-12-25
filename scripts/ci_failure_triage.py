"""Deterministic CI failure classifier and sniper-brief generator.

Classifies raw CI logs or JSON failure reports into canonical failure classes,
extracts unique ``file:line`` anchors, and emits either structured JSON or a
ready-to-launch Markdown sniper brief. Optionally ingests classified failures
into ``.ops/graveyard.jsonl`` v2.0 and compiles ``.ops/graveyard_scars_index.json``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any

SCHEMA_VERSION = "1.0"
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
    "unknown": {
        "offending_gap": "CI failure did not match any known deterministic friction family signature.",
        "recommended_permanent_fix": "Inspect the raw CI logs manually and add a deterministic signature to FAILURE_FAMILY_CATALOG once the root cause is identified.",
        "target_files": [],
    },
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

# High-precision family patterns checked before generic classify_failure() fallback.
_FAMILY_HIGH_PRECISION_RULES: tuple[tuple[str, float, str, re.Pattern[str]], ...] = (
    (
        "oss_shield_hit",
        0.95,
        "Detected OSS-Shield, PI-001, policy, or secret-scan violation.",
        re.compile(
            r"(?:\bPI-001\b|"
            r"(?:\bOSS[-_\s]?Shield\b|\boss_shield\b)[^\r\n]*"
            r"(?:\bfail\w*|\berror\b|\bviolat\w*|\bblock\w*|\bdetect\w*|\bhit\b|\bforbidden\b|"
            r"\bsecret\s+scan\s+fail\w*|\bpolicy\s+violat\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        "bare_scripts_import",
        0.95,
        "Detected unguarded bare `scripts` import or test_no_bare_scripts_import failure.",
        re.compile(
            r"(?:\btest_no_bare_scripts_import\b|"
            r"\bbare\s+(?:`?from\s+scripts`?|`?scripts`?)\s+import\b|"
            r"\bunguarded\s+(?:from|import)\s+scripts\b|"
            r"No\s+module\s+named\s+['\"]scripts(?:\.[^'\"]*)?['\"]|"
            r"(?:from\s+scripts(?:\.[A-Za-z0-9_]+)*\s+import\b|import\s+scripts(?:\.[A-Za-z0-9_]+)*\b)"
            r"[^\r\n]*(?:unguarded|forbidden|violation|bare|ModuleNotFoundError|ImportError))",
            re.IGNORECASE,
        ),
    ),
    (
        "sys_path_mutation",
        0.95,
        "Detected forbidden sys.path mutation or test_no_sys_path_mutations failure.",
        re.compile(
            r"(?:\btest_no_sys_path_mutations\b|"
            r"\bsys\.path\.(?:insert|append)\b|"
            r"\bsys\.path\s+(?:was\s+)?(?:mutat\w*|leak\w*|pollut\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        "missing_wheel_package",
        0.92,
        "Detected wheel packaging omission or missing packaged module under PYTHONPATH=\"\".",
        re.compile(
            r"(?:\btest_packaging_and_hygiene\b|"
            r"\bpyproject\.toml\b[^\r\n]*(?:wheel|packag\w*|omit\w*|omission|missing|include)|"
            r"\bwheel\b[^\r\n]*(?:missing|omit\w*|omission|fail\w*|error|packag\w*|not\s+found|import)|"
            r"\bmissing\s+packaged\s+module\b|"
            r"PYTHONPATH=[\"']{2}[^\r\n]*(?:ModuleNotFoundError|No\s+module\s+named|missing|fail\w*)|"
            r"(?:ModuleNotFoundError|No\s+module\s+named)[^\r\n]*PYTHONPATH=[\"']{2})",
            re.IGNORECASE,
        ),
    ),
    (
        "stale_worktree_lock",
        0.92,
        "Detected stale git index.lock, worktree lock contention, or TrainLockHeldError.",
        re.compile(
            r"(?:\bindex\.lock\b|"
            r"\bTrainLockHeldError\b|"
            r"\bis\s+already\s+used\s+by\s+worktree\b|"
            r"\bstale\s+(?:worktree\s+)?lock\b|"
            r"\bworktree\s+lock\b[^\r\n]*(?:stale|held|exist\w*|fail\w*|error|cannot))",
            re.IGNORECASE,
        ),
    ),
    (
        "lint_hygiene",
        0.90,
        "Detected lint, typing, public hygiene, stub audit, or anti-theater guard failure.",
        re.compile(
            r"(?:(?:[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+:\d+(?::\d+)?\s*:?\s*\b[EFW]\d{3}\b)|"
            r"(?:\bFAILED\b[^\r\n]*(?:check_public_hygiene|borax_stub_audit|anti_theater_guard|hygiene))|"
            r"(?:\b(?:check_public_hygiene|borax_stub_audit|anti_theater_guard)\b[^\r\n]*"
            r"(?:\bfail\w*|\berror\b|\bviolat\w*|\bforbidden\b|\bstub\w*|\btheater\b|\bdetect\w*|\bleak\w*|"
            r"\bblock\w*|\bfound\s+[1-9]\d*\b|\bexit(?:ed)?\s+(?:with\s+)?(?:code\s+)?[1-9]\d*))|"
            r"(?:\b(?:ruff|flake8|mypy|eslint|black|isort|hygiene)\b[^\r\n]*"
            r"(?:\bfail\w*|\berror\b|\bviolat\w*|\bforbidden\b|\bfound\s+\d+\s+(?:error|issue|problem)s?\b)))",
            re.IGNORECASE,
        ),
    ),
)

_CHECK_NAME_FAMILY_RULES: tuple[tuple[str, float, str, re.Pattern[str]], ...] = (
    (
        "oss_shield_hit",
        0.70,
        "Failing check name indicates an OSS-Shield / secret-scan check.",
        re.compile(r"(?:\boss[-_\s]?shield\b|\bpi-?001\b|\bsecret[-_\s]?scan\b)", re.IGNORECASE),
    ),
    (
        "bare_scripts_import",
        0.70,
        "Failing check name indicates a bare scripts import check.",
        re.compile(r"\bbare[-_\s]?scripts\b", re.IGNORECASE),
    ),
    (
        "sys_path_mutation",
        0.70,
        "Failing check name indicates a sys.path mutation check.",
        re.compile(r"\bsys[-_\s]?path\b", re.IGNORECASE),
    ),
    (
        "missing_wheel_package",
        0.70,
        "Failing check name indicates a wheel or packaging check.",
        re.compile(r"(?:\bpackag\w*|\bwheel\b)", re.IGNORECASE),
    ),
    (
        "stale_worktree_lock",
        0.70,
        "Failing check name indicates a worktree or lock check.",
        re.compile(r"(?:worktree[-_\s]?lock|index\.lock|train[-_\s]?lock)", re.IGNORECASE),
    ),
    (
        "lint_hygiene",
        0.70,
        "Failing check name indicates a hygiene, lint, or static guard check.",
        re.compile(
            r"(?:\bhygiene\b|\blint\b|\bruff\b|\bflake8\b|\bmypy\b|\banti[-_\s]?theater\b|\bborax[-_\s]?stub\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "timeout_flake",
        0.65,
        "Failing check name indicates a timeout or flake condition.",
        re.compile(r"(?:\btimeout\b|\bflake\b)", re.IGNORECASE),
    ),
)

_BARE_SCRIPTS_FALLBACK_RE = re.compile(
    r"No\s+module\s+named\s+['\"]scripts(?:\.[^'\"]*)?['\"]",
    re.IGNORECASE,
)
_WHEEL_PACKAGING_FALLBACK_RE = re.compile(
    r"(?:\bwheel\b|\bpackaging\b|\bpyproject\.toml\b|PYTHONPATH=[\"']{2}|"
    r"No\s+module\s+named\s+['\"]fractalpus(?:\.[^'\"]*)?['\"])",
    re.IGNORECASE,
)

# Priority-ordered rules: (failure_class, confidence, rule_name, reason, pattern)
_CLASSIFICATION_RULES: tuple[tuple[str, float, str, str, re.Pattern[str]], ...] = (
    (
        "oss_shield_pi001",
        0.95,
        "oss_shield_pi001",
        "Detected OSS-Shield PI-001 prompt-injection fixture violation.",
        re.compile(
            r"(?:\bPI-001\b|"
            r"(?:\bOSS[-_\s]?Shield\b|\boss_shield\b)[^\r\n]*(?:\bfail\w*|\berror\b|\bviolat\w*|\bblock\w*|\bdetect\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        "module_not_found",
        0.95,
        "module_not_found",
        "Detected missing Python module or import failure.",
        re.compile(
            r"(?:\bModuleNotFoundError\b|ImportError:\s*No module named\b|No module named\s+['\"][^'\"]+['\"])",
            re.IGNORECASE,
        ),
    ),
    (
        "sys_path_mutation",
        0.90,
        "sys_path_mutation",
        "Detected sys.path mutation or leakage across tests.",
        re.compile(
            r"(?:sys\.path\.(?:insert|append)\s*\(|sys\.path\s+(?:was\s+)?(?:mutated|leaked|pollut\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        "lint_hygiene",
        0.85,
        "lint_hygiene",
        "Detected lint, formatting, typing, or repository hygiene failure.",
        re.compile(
            r"(?:(?:[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+:\d+(?::\d+)?\s*:?\s*\b[EFW]\d{3}\b)|"
            r"(?:\b[EFW]\d{3}\b.*(?:lint|style|format|unused|undefined|indentation))|"
            r"(?:\b(?:ruff|flake8|mypy|eslint|black|isort|hygiene)\b[^\r\n]*"
            r"(?:\bfail\w*|\berror\b|\bviolat\w*|\bforbidden\b|\bfound\s+\d+\s+(?:error|issue|problem)s?\b)))",
            re.IGNORECASE,
        ),
    ),
    (
        "timeout_flake",
        0.75,
        "timeout_flake",
        "Detected timeout, connection reset, or flaky execution symptom.",
        re.compile(
            r"(?:\bTimeoutError\b|\btimed\s+out\b|\btimeout\s+exceeded\b|"
            r"\bDeadlineExceeded\b|\bflaky\b|\bConnectionResetError\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "test_regression",
        0.70,
        "test_regression",
        "Detected test assertion or pytest failure regression.",
        re.compile(
            r"(?:\bAssertionError\b|\bFAILED\s+\S+|^\s*E\s+assert\b|"
            r"^=+\s*\d+\s+failed\b)",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
)

_TRACEBACK_ANCHOR_RE = re.compile(
    r'File\s+"([^"\r\n]+)",\s*line\s+(\d+)'
)
_PATH_LINE_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])((?:[A-Za-z]:[\\/])?[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.[A-Za-z][A-Za-z0-9_]{0,10}):(\d+)(?!\d)"
)
_TEST_ANCHOR_RE = re.compile(r"(?:^|/)tests/test_[^:/\s]+\.py$")

# Pytest/CI failure parsing regexes (folded from scripts/ci_failure_repro_draft.py)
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

# Normalization regexes for deterministic fingerprinting
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{12,}\b")
_LINE_NUM_WORD_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_COLON_LINE_RE = re.compile(r":\d+(?::\d+)?\b")
_FOUR_PLUS_DIGITS_RE = re.compile(r"\b\d{4,}\b")
_SYMBOL_TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_INDEX_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")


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

    # Use graveyard_graph v2.0 if it exposes compile_graveyard_index / record_graveyard_scar,
    # while ALWAYS enforcing fingerprint/scar_id dedup and P2 candidate->active promotion.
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
                    # If this scar was promoted to active by a hit event and gg_compile
                    # didn't include it (because v2.0 hit event didn't update state), use stdlib compiler.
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


def _build_evidence_snippet(searchable_text: str, match: re.Match[str] | None) -> str:
    max_len = 240
    if not searchable_text.strip():
        return ""

    if match is None:
        snippet = " ".join(searchable_text.strip().split())
        return snippet[:max_len]

    line_start = searchable_text.rfind("\n", 0, match.start()) + 1
    line_end = searchable_text.find("\n", match.end())
    if line_end == -1:
        line_end = len(searchable_text)
    line = searchable_text[line_start:line_end].strip()
    if not line:
        line = searchable_text[max(0, match.start() - 40) : match.end() + 80].strip()
    if len(line) > max_len:
        return line[: max_len - 3] + "..."
    return line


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


def classify_failure(text: str) -> dict[str, Any]:
    """Classify a CI failure log or JSON report into a structured triage dict."""
    searchable = _prepare_searchable_text(text)
    anchors = extract_anchors(searchable)

    failure_class = "unknown"
    confidence = 0.20
    matched_rule = "fallback_unknown"
    reason = "No deterministic failure signature matched the provided CI output."
    matched: re.Match[str] | None = None

    for cls_name, cls_conf, rule_name, cls_reason, pattern in _CLASSIFICATION_RULES:
        m = pattern.search(searchable)
        if m is not None:
            failure_class = cls_name
            confidence = cls_conf
            matched_rule = rule_name
            reason = cls_reason
            matched = m
            break

    evidence_snippet = _build_evidence_snippet(searchable, matched)
    verification_command = _build_verification_command(failure_class, anchors)
    sniper_brief = _build_sniper_brief(
        failure_class=failure_class,
        reason=reason,
        anchors=anchors,
        verification_command=verification_command,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "failure_class": failure_class,
        "confidence": confidence,
        "reason": reason,
        "matched_rule": matched_rule,
        "evidence_snippet": evidence_snippet,
        "anchors": anchors,
        "verification_command": verification_command,
        "sniper_brief": sniper_brief,
    }


def _copy_cure_template(family_id: str) -> dict[str, Any]:
    raw = FAILURE_FAMILY_CATALOG.get(family_id, FAILURE_FAMILY_CATALOG["unknown"])
    return {
        "offending_gap": str(raw["offending_gap"]),
        "recommended_permanent_fix": str(raw["recommended_permanent_fix"]),
        "target_files": list(raw["target_files"]),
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


def classify_failure_family(text: str, *, check_name: str = "") -> dict[str, Any]:
    """Classify a CI failure into a canonical friction family with cure template."""
    raw_text = str(text or "")
    check_label = str(check_name or "").strip()
    searchable = _prepare_searchable_text(raw_text)
    anchors = extract_anchors(searchable)
    nodeids = parse_pytest_failures(searchable)["nodeids"]

    family_id = "unknown"
    confidence = 0.20
    reason = "No deterministic friction family signature matched the provided CI output."
    matched: re.Match[str] | None = None

    for candidate_id, candidate_conf, candidate_reason, pattern in _FAMILY_HIGH_PRECISION_RULES:
        m = pattern.search(searchable)
        if m is not None:
            family_id = candidate_id
            confidence = candidate_conf
            reason = candidate_reason
            matched = m
            break

    legacy: dict[str, Any] | None = None
    if family_id == "unknown":
        legacy = classify_failure(raw_text)
        legacy_class = str(legacy.get("failure_class") or "unknown")
        if legacy_class == "oss_shield_pi001":
            family_id = "oss_shield_hit"
            confidence = float(legacy.get("confidence") or 0.95)
            reason = str(legacy.get("reason") or "Detected OSS-Shield / PI-001 violation.")
        elif legacy_class == "module_not_found":
            if _BARE_SCRIPTS_FALLBACK_RE.search(searchable):
                family_id = "bare_scripts_import"
                confidence = 0.90
                reason = "Detected missing `scripts` module import error."
            elif _WHEEL_PACKAGING_FALLBACK_RE.search(searchable):
                family_id = "missing_wheel_package"
                confidence = 0.85
                reason = "Detected missing packaged module under wheel/packaging/PYTHONPATH context."
            else:
                family_id = "module_not_found"
                confidence = float(legacy.get("confidence") or 0.90)
                reason = str(legacy.get("reason") or "Detected missing Python module or import failure.")
        elif legacy_class in ("sys_path_mutation", "lint_hygiene", "timeout_flake", "test_regression"):
            family_id = legacy_class
            confidence = float(legacy.get("confidence") or 0.70)
            reason = str(legacy.get("reason") or f"Mapped from failure class `{legacy_class}`.")

    if family_id == "unknown" and check_label:
        for candidate_id, candidate_conf, candidate_reason, pattern in _CHECK_NAME_FAMILY_RULES:
            if pattern.search(check_label):
                family_id = candidate_id
                confidence = candidate_conf
                reason = candidate_reason
                break

    if matched is not None:
        symptom = _build_evidence_snippet(searchable, matched)
    elif legacy is not None and str(legacy.get("evidence_snippet") or "").strip():
        symptom = str(legacy["evidence_snippet"]).strip()
    elif nodeids:
        symptom = nodeids[0]
    elif check_label:
        symptom = check_label
    else:
        symptom = family_id

    fingerprint = compute_fingerprint(
        symptom,
        file_globs=_extract_file_globs(anchors, nodeids),
        tools=["ci_check"],
        symbols=[family_id, *nodeids[:5]],
        source="friction_family",
    )

    return {
        "family_id": family_id,
        "confidence": confidence,
        "check_name": check_label,
        "reason": reason,
        "anchors": anchors,
        "nodeids": nodeids,
        "fingerprint": fingerprint,
        "cure_template": _copy_cure_template(family_id),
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


def triage_pr_failure(pr_data: dict[str, Any], *, failed_log_text: str = "") -> dict[str, Any]:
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

    family_classification = classify_failure_family(combined_text, check_name=primary_check)
    legacy_classification = classify_failure(combined_text)

    family_id = str(family_classification["family_id"])
    fingerprint = str(family_classification["fingerprint"])
    anchors = list(family_classification["anchors"])
    failed_nodeids = list(family_classification["nodeids"])
    cure_template = _copy_cure_template(family_id)

    raw_symptom = (
        str(legacy_classification.get("evidence_snippet") or "").strip()
        or (failed_nodeids[0] if failed_nodeids else "")
        or primary_check
        or family_id
    )
    symptom = _normalize_symptom_text(raw_symptom, max_len=300)

    verify_cmd = str(legacy_classification.get("verification_command") or "pytest").strip()
    perm_fix = str(cure_template.get("recommended_permanent_fix") or "").strip()
    remediation = f"{perm_fix} Verify with `{verify_cmd}`." if perm_fix else f"Verify with `{verify_cmd}`."

    return {
        "schema_version": SCHEMA_VERSION,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "branch": branch,
        "family_id": family_id,
        "failure_class": str(legacy_classification.get("failure_class") or "unknown"),
        "confidence": family_classification["confidence"],
        "reason": family_classification["reason"],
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

    return "\n".join(
        [
            f"# {brief.get('title', 'CI Failure Triage')}",
            "",
            f"- **Failure Class:** `{result.get('failure_class', 'unknown')}`",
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Classify CI failure logs and emit JSON or a Markdown sniper brief."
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
        "--ingest-graveyard",
        action="store_true",
        help="Ingest the classified failure into <repo-root>/.ops/graveyard.jsonl and compile the scar index.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root for .ops/graveyard.jsonl and .ops/graveyard_scars_index.json (default: cwd).",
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

    result = classify_failure(raw_text)
    if args.ingest_graveyard:
        repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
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
