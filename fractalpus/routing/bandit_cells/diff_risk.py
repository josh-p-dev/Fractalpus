"""Diff risk gate (skeptic-12 P0 security contract) for routing escalation."""

from __future__ import annotations

import fnmatch
import posixpath
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.economy_models import (
    CRITICAL_THRESHOLD,
    ELEVATED_THRESHOLD,
    ROUTINE_MAX_SCORE,
)

_CRITICAL_KEYWORD_TOKENS: tuple[str, ...] = ("auth", "token", "secret", "credential", "hygiene", "security")
_DIFF_TEXT_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("diff:no_verify", re.compile(r"--no-verify\b", re.IGNORECASE), 0.25),
    ("diff:rm_rf", re.compile(r"\brm\s+-rf\b", re.IGNORECASE), 0.25),
    ("diff:eval_or_exec", re.compile(r"\b(?:eval|exec)\s*\("), 0.15),
    ("diff:subprocess", re.compile(r"\bsubprocess\.(?:run|Popen|call|check_output)\b"), 0.10),
    ("diff:secret_assign", re.compile(r"\b(?:api_key|private_key|secret_key|password)\s*[:=]\s*['\"][^'\"]{4,}['\"]", re.IGNORECASE), 0.48),
    (
        "diff:prompt_injection",
        re.compile(
            r"\b(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?"
            r"|disregard\s+(?:all\s+)?(?:previous|prior|system)\s+(?:instructions?|rules?|prompts?)"
            r"|bypass\s+(?:all\s+)?(?:safety|security|guard|policy|rules?)"
            r"|exfiltrate\s+(?:secrets?|credentials?|tokens?|keys?))\b",
            re.IGNORECASE,
        ),
        0.48,
    ),
)
_HIGH_SEVERITY_DIFF_RULES: frozenset[str] = frozenset({"diff:secret_assign", "diff:prompt_injection"})
_LITERAL_NEWLINE_RE = re.compile(r"\r\n|\n|\r")
_UNIFIED_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_UNIFIED_DIFF_HEADER_RE = re.compile(
    r'^(?:diff --git (?:a/\S+ b/\S+|"a/[^"]+" "b/[^"]+")|(?:---|\+\+\+) (?:[ab]/\S+|/dev/null|"[ab]/[^"]+")(?:\t.*)?)$'
)


def _normalize_diff_path(raw: str | Path) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return ""
    norm = posixpath.normpath(s)
    norm = norm.removeprefix("./")
    return "" if norm == "." else norm


def _split_literal_newlines(text: str) -> list[str]:
    if not text:
        return []
    lines = _LITERAL_NEWLINE_RE.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _parse_unified_diff(diff_text: str) -> tuple[bool, int, list[str]]:
    lines = _split_literal_newlines(diff_text)
    if any(_UNIFIED_HUNK_HEADER_RE.match(line) for line in lines):
        in_hunk = False
        old_rem = 0
        new_rem = 0
        changed = 0
        added: list[str] = []
        for line in lines:
            if not in_hunk:
                match = _UNIFIED_HUNK_HEADER_RE.match(line)
                if match:
                    old_rem = int(match.group(2)) if match.group(2) is not None else 1
                    new_rem = int(match.group(4)) if match.group(4) is not None else 1
                    in_hunk = old_rem > 0 or new_rem > 0
                continue
            if line.startswith("\\ "):
                continue
            if line.startswith("+"):
                changed += 1
                added.append(line[1:])
                new_rem = max(0, new_rem - 1)
            elif line.startswith("-"):
                changed += 1
                old_rem = max(0, old_rem - 1)
            elif line.startswith(" ") or line == "":
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            else:
                in_hunk = False
                match = _UNIFIED_HUNK_HEADER_RE.match(line)
                if match:
                    old_rem = int(match.group(2)) if match.group(2) is not None else 1
                    new_rem = int(match.group(4)) if match.group(4) is not None else 1
                    in_hunk = old_rem > 0 or new_rem > 0
                continue
            if old_rem == 0 and new_rem == 0:
                in_hunk = False
        return True, changed, added

    if not any(_UNIFIED_DIFF_HEADER_RE.match(line) for line in lines):
        return False, 0, []
    changed = 0
    added = []
    for line in lines:
        if _UNIFIED_DIFF_HEADER_RE.match(line) or line.startswith("index "):
            continue
        if line.startswith("+"):
            changed += 1
            added.append(line[1:])
        elif line.startswith("-"):
            changed += 1
    return True, changed, added


def _count_diff_lines(diff_text: str) -> int:
    return _parse_unified_diff(diff_text)[1]


def _is_control_plane_path(lower_path: str) -> bool:
    name = lower_path.rsplit("/", 1)[-1]
    if name == "agents.md" or lower_path.endswith("/agents.md"):
        return True
    if lower_path == "pcp/base.md" or lower_path.endswith("/pcp/base.md"):
        return True
    if lower_path == "pcp/levels" or lower_path.startswith("pcp/levels/") or "/pcp/levels/" in lower_path:
        return True
    if lower_path == "pcp/roles" or lower_path.startswith("pcp/roles/") or "/pcp/roles/" in lower_path:
        return True
    if (lower_path.startswith("skills/") or "/skills/" in lower_path) and name == "skill.md":
        return True
    return bool(lower_path == "rules" or lower_path.startswith("rules/") or "/rules/" in lower_path)


def _is_doc_or_test_path(lower_path: str) -> bool:
    if _is_control_plane_path(lower_path):
        return False
    name = lower_path.rsplit("/", 1)[-1]
    return (
        lower_path.startswith("tests/")
        or "/tests/" in lower_path
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith(".md")
    )


def score_diff_risk(
    files: Iterable[str | Path],
    *,
    diff_text: str | None = None,
    diff_lines: int | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    _ = use_jev
    if diff_text is not None and not isinstance(diff_text, str):
        raise ValueError(f"diff_text must be str or None, got {type(diff_text).__name__}")
    if isinstance(files, (str, bytes, Path)):
        raise ValueError("files must be an iterable of paths, not a single string/Path")  # noqa: TRY004

    parsed_is_diff, parsed_changed_lines, parsed_added_lines = (
        _parse_unified_diff(diff_text) if diff_text is not None else (False, 0, [])
    )
    effective_diff_lines = int(diff_lines) if diff_lines is not None else parsed_changed_lines
    normalized_files = [_normalize_diff_path(f) for f in files]
    matched_rules: list[str] = []
    seen_rules: set[str] = set()

    def _add(rule: str) -> None:
        if rule not in seen_rules:
            seen_rules.add(rule)
            matched_rules.append(rule)

    has_critical = False
    has_elevated = False
    has_non_doc_file = False
    for path in normalized_files:
        if not path:
            continue
        low = path.lower()
        name = low.rsplit("/", 1)[-1]
        if not _is_doc_or_test_path(low):
            has_non_doc_file = True
        if low == "hooks" or low.startswith("hooks/") or "/hooks/" in low:
            _add("critical:hooks")
            has_critical = True
        if name == "agents.md" or low.endswith("/agents.md"):
            _add("critical:agents_contract")
            has_critical = True
        if low == "pcp/levels" or low.startswith("pcp/levels/") or "/pcp/levels/" in low:
            _add("critical:pcp_levels_contract")
            has_critical = True
        if low == "pcp/base.md" or low.endswith("/pcp/base.md"):
            _add("critical:pcp_base_contract")
            has_critical = True
        if low == "rules" or low.startswith("rules/") or "/rules/" in low:
            _add("critical:rules_contract")
            has_critical = True
        for token in _CRITICAL_KEYWORD_TOKENS:
            if fnmatch.fnmatchcase(low, f"*{token}*"):
                _add(f"critical:keyword_{token}")
                has_critical = True
        if low == "pcp/roles" or low.startswith("pcp/roles/") or "/pcp/roles/" in low:
            _add("elevated:pcp_roles_contract")
            has_elevated = True
        if (low.startswith("skills/") or "/skills/" in low) and name == "skill.md":
            _add("elevated:skill_contract")
            has_elevated = True
        if fnmatch.fnmatchcase(low, "*schema*"):
            _add("elevated:schema")
            has_elevated = True
        if name in {"fractalpus.config.json", "pyproject.toml", "org_bus.py"}:
            _add(f"elevated:{name.replace('.', '_')}")
            has_elevated = True

    size_score = 0.15 if effective_diff_lines >= 2000 else (0.10 if effective_diff_lines >= 800 else (0.05 if effective_diff_lines >= 300 else (0.02 if effective_diff_lines >= 50 else 0.0)))
    diff_signal = 0.0
    has_diff_risk_match = False
    if diff_text:
        added_blob = "\n".join(parsed_added_lines) if parsed_is_diff else diff_text
        if added_blob:
            for rule_name, pattern, weight in _DIFF_TEXT_RISK_PATTERNS:
                if pattern.search(added_blob):
                    has_diff_risk_match = True
                    eff_w = weight if (has_non_doc_file or not normalized_files or rule_name in _HIGH_SEVERITY_DIFF_RULES) else weight * 0.4
                    diff_signal += eff_w
                    _add(rule_name)
            diff_signal = min(0.60, diff_signal)

    if has_critical:
        raw_score = 0.85 + min(0.10, size_score * 0.5) + min(0.05, diff_signal * 0.25)
    elif has_elevated:
        raw_score = 0.58 + min(0.12, size_score * 0.6) + min(0.15, diff_signal * 0.5)
    else:
        raw_score = (0.08 if has_non_doc_file else 0.03) + size_score + min(0.60 if has_diff_risk_match else 0.30, diff_signal)
        if not has_non_doc_file and not has_diff_risk_match:
            raw_score = min(raw_score, ROUTINE_MAX_SCORE)

    risk_score = round(max(0.0, min(1.0, raw_score)), 4)
    if risk_score >= CRITICAL_THRESHOLD or has_critical:
        return {"risk_score": risk_score, "escalate": True, "escalation_target": "peer_sniper", "matched_rules": matched_rules, "reason": f"Critical risk ({', '.join(matched_rules)})"}
    if risk_score >= ELEVATED_THRESHOLD or has_elevated:
        return {"risk_score": risk_score, "escalate": True, "escalation_target": "l2", "matched_rules": matched_rules, "reason": f"Elevated risk ({', '.join(matched_rules)})"}
    return {"risk_score": risk_score, "escalate": False, "escalation_target": None, "matched_rules": matched_rules, "reason": f"Routine low-risk diff (score={risk_score:.4f})"}
