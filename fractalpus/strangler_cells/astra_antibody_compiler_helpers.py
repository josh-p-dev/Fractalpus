"""Extracted pure helpers for ``fractalpus.graveyard_cells.astra_antibody_compiler``.

Pure-stdlib Python 3.10+ module (safe under ``python -I`` / ``PYTHONPATH=""``)
containing validation, normalization, provenance, AST predicate evaluation, and
Python comment/docstring masking helpers. Zero circular imports.
"""

from __future__ import annotations

import ast
import fnmatch
import io
import json
import re
import tokenize
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_TTL_DAYS = 90
_VALID_SOURCES = frozenset({"astra", "graveyard"})
_VALID_SEVERITIES = frozenset({"P0", "P1", "P2"})
_VALID_KINDS = frozenset({"ast", "regex"})
_INACTIVE_LIFECYCLE_STATES = frozenset(
    {
        "inactive",
        "retired",
        "expired",
        "superseded",
        "quarantined",
        "hardened_by_test",
        "archived",
        "resolved",
        "closed",
    }
)
_LIFECYCLE_EVENTS = frozenset(
    {"hit", "prevented", "harden", "supersede", "quarantine", "expire"}
)

_SEVERITY_ALIASES: dict[str, str] = {
    "P0": "P0",
    "CRITICAL": "P0",
    "BLOCKER": "P0",
    "SEV0": "P0",
    "P1": "P1",
    "HIGH": "P1",
    "MAJOR": "P1",
    "SEV1": "P1",
    "P2": "P2",
    "MEDIUM": "P2",
    "MODERATE": "P2",
    "SEV2": "P2",
}

_MARKDOWN_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|\-\s*|\*\s*)?(?:\*\*)?\[?(P[012])\]?(?:\*\*)?\s*[:\-–—]\s*(.+)$",
    re.IGNORECASE,
)
_BACKTICK_RE = re.compile(r"`([^`\n]{2,120})`")
_IMPORT_TEXT_RE = re.compile(
    r"\b(?:from\s+([a-zA-Z_][\w.]*)\s+import|import\s+([a-zA-Z_][\w.]*))\b"
)
_PROHIBITION_CUE_RE = re.compile(
    r"\b(?:avoid|never|ban|banned|forbid|forbidden|do\s+not|don't|disallow|disallowed|prohibit|prohibited|must\s+not|no)\b",
    re.IGNORECASE,
)
_POSITIVE_RECOMMENDATION_CUE_RE = re.compile(
    r"^\s*(?:use|prefer|replace\s+with|switch\s+to|migrate\s+to)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"(?:\.(?:\s+|$)|[!?;,\n]+|(?<=:)(?=\s|$))")
_SHA256_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_RECEIPT_EXIT_RE = re.compile(r"\b(?:exit|rc|returncode)\s*[:=]?\s*[1-9]\d*\b", re.IGNORECASE)
_RECEIPT_CMD_FAIL_RE = re.compile(
    r"\b(?:failed|failure|error|traceback|assertionerror|pytest|ruff|mypy|p0|p1)\b",
    re.IGNORECASE,
)
_RECEIPT_JSON_KEY_HINTS = ("exit", "status", "error", "sha256", "receipt", "cmd", "command")
_FILENAME_TUPLE_ITEM_RE = re.compile(r"^[a-zA-Z0-9_.\-/]+$")
_TREG_MIN_FIRINGS = 10
_TREG_MAX_OVERRIDE_RATIO = 0.15
_FILE_PATH_EXTENSIONS = (".json", ".jsonl", ".md", ".txt", ".yaml", ".yml")

_BUCKET_A_LEAK_RE = re.compile(
    r"(?:"
    r"[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\\/\s]+|"
    r"(?<![\w.])/(?:Users|home)/[^/\s]+/|"
    r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|xoxb-[A-Za-z0-9-]{16,}|AIza[0-9A-Za-z_-]{20,})"
    r")",
    re.IGNORECASE,
)


def _has_bucket_a_leak(value: Any) -> bool:
    """Return True if *value* contains a machine-local home path or secret token prefix."""
    if not isinstance(value, str) or not value:
        return False
    return bool(_BUCKET_A_LEAK_RE.search(value))


def _rule_sort_key(rule: Any) -> tuple[str, str, str]:
    """Deterministic canonical ordering key for compiled antibody rules."""
    return (rule.severity, rule.source, rule.rule_id)


def _is_valid_sha256_digest(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.match(value.strip()))


def _is_valid_receipt_value(val: str) -> bool:
    s = str(val or "").strip()
    if not s:
        return False
    if _SHA256_HEX_RE.match(s):
        return True
    if s.startswith("{"):
        try:
            parsed = json.loads(s)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict) and any(
            any(hint in str(k).lower() for hint in _RECEIPT_JSON_KEY_HINTS)
            for k in parsed
        ):
            return True
    try:
        if len(s) < 1024 and Path(s).is_file():
            return True
    except (OSError, ValueError):
        pass
    return bool(_RECEIPT_EXIT_RE.search(s) or _RECEIPT_CMD_FAIL_RE.search(s))


def _has_valid_v2_receipt_provenance(rec: dict[str, Any]) -> bool:
    """Validate v2 scar receipt provenance consistently with scar_store._is_active_verified_scar."""
    is_v2_schema = str(rec.get("schema_version") or "").strip().startswith("2")
    raw_trust_tier = str(rec.get("trust_tier") or "").strip().lower()
    is_tier_verified = raw_trust_tier == "receipt_verified"
    has_unverified_tier = bool(raw_trust_tier) and not is_tier_verified
    has_receipt_verified_flag = rec.get("receipt_verified") is True

    if rec.get("receipt_verified") is False or has_unverified_tier:
        return False

    if is_v2_schema and (not has_receipt_verified_flag or not is_tier_verified):
        return False

    if "falsifying_receipt_sha256" in rec and rec["falsifying_receipt_sha256"] is not None:
        return _is_valid_sha256_digest(rec["falsifying_receipt_sha256"])

    is_v2_verified = is_tier_verified or has_receipt_verified_flag or is_v2_schema
    if not is_v2_verified:
        return True

    receipt_items: list[str] = []
    for k in ("falsifying_receipt", "falsified_by"):
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            receipt_items.append(v.strip())
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str) and item.strip():
                    receipt_items.append(item.strip())
    if not receipt_items:
        return False
    return any(_is_valid_receipt_value(item) for item in receipt_items)


def _parse_filename_tuple_literal(literal: str, tags: tuple[str, ...]) -> tuple[str, ...] | None:
    """Detect ssot_drift comma-joined sorted filename-tuple literals."""
    if "," not in literal:
        return None
    parts = [p.strip() for p in literal.split(",") if p.strip()]
    if len(parts) < 2:
        return None
    if "filename_tuple" in tags:
        return tuple(sorted(set(parts)))
    if len(parts) >= 3 and parts == sorted(set(parts)) and all(
        _FILENAME_TUPLE_ITEM_RE.match(p) and ("." in p or "/" in p) for p in parts
    ):
        return tuple(parts)
    return None


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    """Safely parse a non-negative integer counter without aborting on malformed input."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        return int(value) if value >= 0 else default
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
            return parsed if parsed >= 0 else default
        except ValueError:
            return default
    return default


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return _utc_now(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_severity(raw: Any, default: str = "P1") -> str:
    if not isinstance(raw, str):
        return default
    cleaned = raw.strip().upper()
    if cleaned in _SEVERITY_ALIASES:
        return _SEVERITY_ALIASES[cleaned]
    return default


def _normalize_globs(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ("*.py",)
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        return tuple(items) if items else ("*.py",)
    if isinstance(raw, (list, tuple, set)):
        items = [str(item).strip() for item in raw if str(item).strip()]
        return tuple(items) if items else ("*.py",)
    return ("*.py",)


def _is_valid_regex(pattern: str) -> bool:
    try:
        re.compile(pattern)
        return True
    except re.error:
        return False


def _merge_rule_globs(existing: Any, incoming: Any) -> Any:
    merged_globs = tuple(sorted(set(existing.file_globs) | set(incoming.file_globs)))
    merged_excludes = tuple(
        sorted(set(existing.exclude_files) | set(incoming.exclude_files))
    )
    if (
        merged_globs == existing.file_globs
        and merged_excludes == existing.exclude_files
    ):
        return existing
    return replace(existing, file_globs=merged_globs, exclude_files=merged_excludes)


def _strip_file_line(value: Any) -> str:
    """Strip optional trailing ':lineno' from a file_line string and normalize to posix."""
    if not isinstance(value, str):
        return ""
    text = value.strip().replace("\\", "/")
    if not text:
        return ""
    return re.sub(r":\d+$", "", text)


def _build_ssot_literal_regex(literal: str, *, is_url: bool = False) -> str:
    """Build a 0%-FP escaped literal regex with appropriate boundary guards."""
    escaped = re.escape(literal)
    if is_url or literal.startswith(("http://", "https://")):
        prefix = r"(?<![\w./-])" if literal[0].isalnum() or literal[0] in "_./-" else ""
        suffix = r"(?![\w./-])" if literal[-1].isalnum() or literal[-1] in "_./-" else ""
        return f"{prefix}{escaped}{suffix}"
    prefix = r"(?<![\w.-])" if literal[0].isalnum() or literal[0] in "_." else ""
    suffix = r"(?![\w.-])" if literal[-1].isalnum() or literal[-1] in "_." else ""
    return f"{prefix}{escaped}{suffix}"


def _looks_like_file_path(text: str) -> bool:
    """Return True if a single-line string looks like a filesystem path."""
    if not text or "\n" in text or len(text) >= 260:
        return False
    if text.startswith(("{", "[", "#", "-", "*")):
        return False
    lower = text.lower()
    if lower.endswith(_FILE_PATH_EXTENSIONS):
        return True
    if text.startswith(("./", "../", ".\\", "..\\", "/", "\\", "~/", "~\\")):
        return True
    return bool(len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in ("/", "\\"))


def _resolve_timestamps(
    created_at: str | None,
    expires_at: str | None,
    *,
    now: datetime | None = None,
    default_ttl_days: int = DEFAULT_TTL_DAYS,
) -> tuple[str, str]:
    ref_now = _utc_now(now)
    ttl_days = max(1, int(default_ttl_days))
    created_dt = _parse_iso_utc(created_at) or ref_now
    expires_dt = _parse_iso_utc(expires_at)
    if expires_dt is None:
        expires_dt = created_dt + timedelta(days=ttl_days)
    return _format_utc(created_dt), _format_utc(expires_dt)


def _infer_ast_predicate(
    text: str,
    *,
    require_prohibition_for_import: bool = False,
) -> tuple[str | None, str]:
    """Infer a deterministic AST predicate from finding text or pattern."""
    lower = text.lower()
    if "bare except" in lower or re.search(r"\bexcept\s*:", text):
        return "bare_except", "except:"
    if "assert_mock_return_value" in lower or (
        "return_value" in lower and "assert" in lower
    ):
        return "assert_mock_return_value", "assert *.return_value"
    if "shell=true" in lower:
        for fn in (
            "subprocess.run",
            "subprocess.Popen",
            "subprocess.call",
            "subprocess.check_call",
            "subprocess.check_output",
        ):
            if fn.lower() in lower:
                return f"call:{fn}:shell=True", f"{fn}(..., shell=True)"
        return "call:subprocess.run:shell=True", "subprocess.run(..., shell=True)"
    if "pickle.loads" in lower:
        return "call:pickle.loads", "pickle.loads("
    if "pickle.load" in lower:
        return "call:pickle.load", "pickle.load("
    if "os.system" in lower:
        return "call:os.system", "os.system("
    if re.search(r"\beval\s*\(", text):
        return "call:eval", "eval("
    if re.search(r"\bexec\s*\(", text):
        return "call:exec", "exec("
    if require_prohibition_for_import:
        carry_prohibition = False
        for raw_clause in _CLAUSE_SPLIT_RE.split(text):
            clause = raw_clause.strip()
            if not clause or clause.startswith("```"):
                continue
            ends_with_colon = clause.endswith(":")
            body = clause[:-1].strip() if ends_with_colon else clause
            has_prohibition = bool(_PROHIBITION_CUE_RE.search(body))
            has_positive = bool(_POSITIVE_RECOMMENDATION_CUE_RE.search(body))
            imp_match = _IMPORT_TEXT_RE.search(body)
            if imp_match:
                if has_positive and not has_prohibition:
                    carry_prohibition = False
                    continue
                if has_prohibition or carry_prohibition:
                    mod = imp_match.group(1) or imp_match.group(2)
                    if mod:
                        return f"import:{mod}", f"import {mod}"
                carry_prohibition = ends_with_colon and has_prohibition and not has_positive
                continue
            if ends_with_colon:
                carry_prohibition = has_prohibition and not has_positive
            else:
                carry_prohibition = False
    else:
        imp_match = _IMPORT_TEXT_RE.search(text)
        if imp_match:
            mod = imp_match.group(1) or imp_match.group(2)
            if mod:
                return f"import:{mod}", f"import {mod}"
    return None, ""


def _extract_regex_pattern(text: str) -> str:
    """Extract a safe regex pattern from a finding description."""
    match = _BACKTICK_RE.search(text)
    if match:
        return re.escape(match.group(1).strip())
    return ""


def _parse_markdown_findings(text: str) -> list[dict[str, Any]]:
    """Extract P0/P1 finding blocks from markdown text."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in text.splitlines():
        match = _MARKDOWN_HEADING_RE.match(raw_line)
        if match:
            if current is not None:
                entries.append(current)
            sev = match.group(1).upper()
            title = match.group(2).strip()
            current = {
                "severity": sev,
                "reason": title,
                "text": title,
            }
        elif current is not None and raw_line.strip():
            current["text"] = f"{current['text']}\n{raw_line.strip()}"
    if current is not None:
        entries.append(current)
    return entries


def _matches_globs(rel_posix: str, filename: str, globs: Sequence[str]) -> bool:
    for pattern in globs:
        if fnmatch.fnmatch(rel_posix, pattern) or fnmatch.fnmatch(filename, pattern):
            return True
    return False


def _dotted_name(node: Any) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        if parent:
            return f"{parent}.{node.attr}"
        return node.attr
    return None


def _build_import_alias_map(tree: Any) -> dict[str, str]:
    """Map local imported names/aliases to their canonical dotted module/symbol names."""
    alias_map: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    alias_map[alias.asname] = alias.name
                else:
                    top = alias.name.split(".", 1)[0]
                    alias_map.setdefault(top, top)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if not mod:
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                alias_map[local_name] = f"{mod}.{alias.name}"
    return alias_map


def _resolve_callee(callee: str | None, alias_map: dict[str, str]) -> str | None:
    if not callee:
        return None
    if callee in alias_map:
        return alias_map[callee]
    if "." in callee:
        head, tail = callee.split(".", 1)
        if head in alias_map:
            return f"{alias_map[head]}.{tail}"
    return callee


def _ast_literal_matches(node: Any, expected: str) -> bool:
    if not isinstance(node, ast.Constant):
        return False
    val = node.value
    if expected == "True":
        return val is True
    if expected == "False":
        return val is False
    if expected == "None":
        return val is None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return str(val) == expected
    if isinstance(val, str):
        return val == expected or val == expected.strip("'\"")
    return False


def _node_uses_return_value(node: Any) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr == "return_value":
            return True
    return False


def _evaluate_ast_predicate(
    tree: Any,
    predicate: str,
    *,
    import_aliases: dict[str, str] | None = None,
) -> list[tuple[int, str]]:
    """Return ``(line_number, message)`` hits for an AST predicate."""
    hits: list[tuple[int, str]] = []
    pred = predicate.strip()

    if pred == "bare_except":
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                hits.append((getattr(node, "lineno", 1), "Bare 'except:' handler detected"))
        return hits

    if pred == "assert_mock_return_value":
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert) and _node_uses_return_value(node.test):
                hits.append(
                    (
                        getattr(node, "lineno", 1),
                        "Assertion directly tests mock '.return_value'",
                    )
                )
        return hits

    if pred.startswith("import:"):
        target_mod = pred[len("import:") :].strip()
        if not target_mod:
            return hits
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == target_mod or alias.name.startswith(f"{target_mod}."):
                        hits.append(
                            (
                                getattr(node, "lineno", 1),
                                f"Disallowed import '{alias.name}'",
                            )
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == target_mod or mod.startswith(f"{target_mod}."):
                    hits.append(
                        (
                            getattr(node, "lineno", 1),
                            f"Disallowed from-import '{mod}'",
                        )
                    )
        return hits

    if pred.startswith("string_collection:"):
        raw_items = pred[len("string_collection:") :].strip()
        target_items = tuple(sorted({p.strip() for p in raw_items.split(",") if p.strip()}))
        if not target_items:
            return hits
        for node in ast.walk(tree):
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and all(
                isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                for elt in node.elts
            ):
                distinct = tuple(sorted({elt.value for elt in node.elts}))
                if distinct == target_items:
                    hits.append(
                        (
                            getattr(node, "lineno", 1),
                            f"Duplicated string collection ({', '.join(target_items)})",
                        )
                    )
        return hits

    if pred.startswith("call:"):
        rest = pred[len("call:") :].strip()
        if not rest:
            return hits
        kw_name: str | None = None
        kw_val: str | None = None
        if ":" in rest:
            call_target, kw_spec = rest.split(":", 1)
            if "=" in kw_spec:
                kw_name, kw_val = kw_spec.split("=", 1)
                kw_name = kw_name.strip()
                kw_val = kw_val.strip()
        else:
            call_target = rest
        call_target = call_target.strip()
        alias_map = (
            import_aliases
            if import_aliases is not None
            else _build_import_alias_map(tree)
        )

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = _dotted_name(node.func)
            resolved_callee = _resolve_callee(callee, alias_map)
            if callee != call_target and resolved_callee != call_target:
                continue
            if kw_name is not None and kw_val is not None:
                matched_kw = any(
                    kw.arg == kw_name and _ast_literal_matches(kw.value, kw_val)
                    for kw in node.keywords
                )
                if matched_kw:
                    hits.append(
                        (
                            getattr(node, "lineno", 1),
                            f"Disallowed call '{call_target}' with {kw_name}={kw_val}",
                        )
                    )
            else:
                hits.append(
                    (
                        getattr(node, "lineno", 1),
                        f"Disallowed call '{call_target}'",
                    )
                )
        return hits

    return hits


def _collect_docstring_positions(tree: Any) -> set[tuple[int, int]]:
    """Collect ``(lineno, col_offset)`` of module/class/function docstrings."""
    positions: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ) and (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            val_node = node.body[0].value
            positions.add((val_node.lineno, val_node.col_offset))
    return positions


def _mask_python_comments_and_docstrings(source: str, tree: Any | None) -> str:
    """Replace Python comments and docstrings with spaces while keeping line numbers."""
    docstring_pos = _collect_docstring_positions(tree) if tree is not None else set()
    lines = source.splitlines(keepends=True)
    if not lines:
        return source
    char_grid = [list(line) for line in lines]

    def _blank_span(start: tuple[int, int], end: tuple[int, int]) -> None:
        s_line, s_col = start
        e_line, e_col = end
        for line_no in range(s_line, e_line + 1):
            idx = line_no - 1
            if idx < 0 or idx >= len(char_grid):
                continue
            row = char_grid[idx]
            col_start = s_col if line_no == s_line else 0
            col_end = e_col if line_no == e_line else len(row)
            for col in range(max(0, col_start), min(len(row), col_end)):
                if row[col] not in ("\n", "\r"):
                    row[col] = " "

    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type == tokenize.COMMENT or tok.type == tokenize.STRING and tok.start in docstring_pos:
                _blank_span(tok.start, tok.end)
    except (tokenize.TokenError, IndentationError):
        return source

    return "".join("".join(row) for row in char_grid)
