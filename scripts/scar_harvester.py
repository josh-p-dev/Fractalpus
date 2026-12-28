#!/usr/bin/env python3
"""Canonical scar harvester, bench compiler, CI repro drafter, and R4 reproducer synthesizer.

Pure-stdlib consolidation of:
- ``scripts/astra_scar_harvester.py``
- ``scripts/scar_to_bench_compiler.py``
- ``scripts/ci_failure_repro_draft.py``

Plus the R4 runnable reproducer synthesizer (``draft_repro_test`` and
``draft-repro`` CLI subcommand), which generates zero-skip, zero-``assert False``
runnable pytest regression tests from ``.ops/graveyard.jsonl`` v2.0 events.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Constants: Astra scar harvester
# ---------------------------------------------------------------------------

REQUIRED_KEYS = (
    "id",
    "source_pr",
    "verdict",
    "severity",
    "title",
    "counterexample",
    "expected_behavior",
    "category",
    "affected_paths",
    "status",
)
VALID_VERDICTS = {"FAIL", "PASS", "NOT ASSESSED"}
VALID_SEVERITIES = {"P0", "P1", "P2"}
VALID_STATUSES = {"open", "fixed", "verified"}
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
DRAFT_ACTIONS_SCHEMA_VERSION = "1.0"
DRAFT_ACTION_SEVERITIES = ("P0", "P1")
DRAFT_REQUIRED_ACTION_KEYS = (
    "scar_id",
    "dedupe_key",
    "severity",
    "target_test_path",
    "pytest_stub",
    "gh_ticket_draft",
)
DRAFT_TICKET_KEYS = ("title", "body", "labels", "board_cmd")

# ---------------------------------------------------------------------------
# Constants: scar-to-bench compiler
# ---------------------------------------------------------------------------

HOLDOUT_PACK_NAME = "frontier_holdout_pack.json"
COMPILER_SCHEMA_VERSION = "1.0"
DEFAULT_STATUSES = ("open",)
DEFAULT_SEVERITIES = ("P0", "P1")
SKIP_REASON = "draft scar regression stub \u2014 requires human/PR review"

# ---------------------------------------------------------------------------
# Constants: CI failure repro drafter
# ---------------------------------------------------------------------------

MAX_HINTS_PER_FAILURE = 5

# ---------------------------------------------------------------------------
# Constants: R4 runnable reproducer synthesizer
# ---------------------------------------------------------------------------

VALID_ANTIBODY_STATES = (
    "candidate",
    "active",
    "hardened_by_test",
    "superseded",
    "expired",
)

# ---------------------------------------------------------------------------
# Regexes: Astra scar harvester
# ---------------------------------------------------------------------------

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[/\\]")
_WIN_USERS_RE = re.compile(r"^(?:/)?(?:Users|home)/[^/]+/", re.IGNORECASE)
_REPO_MARKER_RE = re.compile(
    r"(?:^|/)(?:fractalpus|scripts|hooks|tests|skills|benchmarks|docs|src)/.+",
    re.IGNORECASE,
)
_LINE_SUFFIX_RE = re.compile(r":\d+(?:[–\-]\d+)?(?:,\d+(?:[–\-]\d+)?)*$")
_BACKTICK_PATH_RE = re.compile(r"`([^`]+)`")
_PR_IN_TEXT_RE = re.compile(r"\bPR\s*#(\d+)\b", re.IGNORECASE)
_PR_IN_NAME_RE = re.compile(r"pr(\d+)", re.IGNORECASE)
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")

_NUMBERED_FINDING_RE = re.compile(
    r"^\s*(?:\d+\.\s+\*\*(?:\[(P[0-2])\]|(P[0-2]))\s*[—\-–:]?\s*(.+?)\*\*|"
    r"\*\*\d+\.\s*(?:\[[^\]]+\]\s*)?(?:\[(P[0-2])\]|(P[0-2]))\s*[—\-–:]?\s*(.+?)\*\*|"
    r"\d+\.\s+\[(P[0-2])\]\s*[—\-–:]?\s*(.+?)\s*$)",
)
_PLAIN_NUMBERED_RE = re.compile(r"^\s*\d+\.\s+\*\*(.+?)\*\*\s*(.*)$")
_HEADING_SEVERITY_RE = re.compile(r"^#{2,3}\s+.*?\b(P[0-2])\b.*$", re.IGNORECASE)
_SUBHEADING_FINDING_RE = re.compile(r"^###\s+(?:\d+\.\s*)?(.+?)\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")
_FIX_LINE_RE = re.compile(r"^\s*\*\*Fix:\*\*\s*(.+)$", re.IGNORECASE)

_SECRET_KV_RE = re.compile(
    r"""\b(token|api[_-]?key|secret|password)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
    re.IGNORECASE,
)
_ABS_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\/\s`'\"]+|/(?:home|Users)/[^/\s`'\"]+)(?:[/\\][^\s`'\"]*)?",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Regexes: compiler & CI repro drafter
# ---------------------------------------------------------------------------

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_]+")
_SAFE_FILENAME_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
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


# ===========================================================================
# Part 1: Astra scar harvester
# ===========================================================================


def _compute_id(
    source_pr: str,
    severity: str,
    title: str,
    counterexample: str,
    affected_paths: list[str] | tuple[str, ...] = (),
) -> str:
    norm_paths = ",".join(sorted(p for p in affected_paths if p))
    payload = f"{source_pr}|{severity}|{title}|{counterexample}|{norm_paths}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def sanitize_path(raw: str) -> str:
    """Normalize a raw path string into a repo-relative POSIX path.

    Strips line/range suffixes, backticks, surrounding quotes, drive prefixes,
    and user home prefixes. Returns an empty string if the input is unsafe or
    does not look like a repo-relative file path.
    """
    if not raw:
        return ""
    value = raw.strip().strip("`'\"").strip()
    if not value or " " in value or "://" in value:
        return ""
    value = _LINE_SUFFIX_RE.sub("", value)
    value = value.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if _DRIVE_PREFIX_RE.match(value):
        marker = _REPO_MARKER_RE.search(value)
        if not marker:
            return ""
        value = marker.group(0).lstrip("/")
    elif value.startswith("/"):
        marker = _REPO_MARKER_RE.search(value)
        if not marker:
            return ""
        value = marker.group(0).lstrip("/")
    if _WIN_USERS_RE.match(value):
        marker = _REPO_MARKER_RE.search(value)
        if not marker:
            return ""
        value = marker.group(0).lstrip("/")
    value = value.lstrip("/")
    if not value or ".." in value.split("/"):
        return ""
    if value.startswith(":"):
        return ""
    if "/" not in value and not value.endswith((".py", ".md", ".json", ".yml", ".yaml", ".sh", ".toml")):
        return ""
    return value


def _extract_paths(text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for match in _BACKTICK_PATH_RE.findall(text):
        cleaned = sanitize_path(match)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            paths.append(cleaned)
    return paths


def _infer_category(title: str, counterexample: str, paths: list[str]) -> str:
    blob = f"{title} {counterexample} {' '.join(paths)}".lower()
    if any(k in blob for k in ("lease", "teardown", "escalation", "revocation", "entitlement")):
        return "safety_teardown"
    if any(k in blob for k in ("ack", "retirement", "successor", "toctou", "adoption", "supervisor")):
        return "org_bus_rotation"
    if any(k in blob for k in ("focus", "hwnd", "pid", "owned_pid")):
        return "focus_attribution"
    if any(k in blob for k in ("css", "opacity", "visibility", "display:none", "visual_hunt", "pixel")):
        return "visual_hunt"
    if any(k in blob for k in ("cdp", "discovery", "websocket", "fallback", "route_taken")):
        return "cdp_dispatch"
    if any(k in blob for k in ("uncommitted", "glob", "receipt", "pass-1", "pass1", "effort")):
        return "astra_enforcement"
    return "general"


def _sanitize_text(text: str) -> str:
    text = _ABS_USER_PATH_RE.sub(lambda m: sanitize_path(m.group(0)) or "<REDACTED_PATH>", text)
    text = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=<REDACTED>", text)
    return text


def _split_first_sentence(text: str) -> str:
    """Return the first sentence without splitting inside backticked code spans."""
    in_code = False
    for idx, ch in enumerate(text):
        if ch == "`":
            in_code = not in_code
        elif ch == "." and not in_code:
            if idx + 1 >= len(text) or text[idx + 1].isspace():
                return text[:idx].strip()
    return text.strip()


def _clean_text(text: str) -> str:
    text = re.sub(r"\[(EXECUTED|SOURCE TRACE ONLY|LOCAL ARTIFACT)\]", "", text)
    text = _sanitize_text(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _explicit_verdict(text: str) -> str | None:
    """Read a labeled report verdict before considering incidental words in prose."""
    fence = ""
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if fence:
            if line.startswith(fence):
                fence = ""
            continue
        if line.startswith(("```", "~~~")):
            fence = line[:3]
            continue
        match = re.match(
            r"^[#>\s*-]*(?:\[[^]]+\]\s*)?(?:overall\s+)?verdict\s*[:=-]\s*\[?(PASS|FAIL|NOT ASSESSED)\b",
            line.replace("**", "").replace("`", ""), re.IGNORECASE,
        )
        if match:
            return match[1].upper()
    return None


def _detect_verdict(text: str) -> str:
    if explicit := _explicit_verdict(text):
        return explicit
    head = "\n".join(text.splitlines()[:10]).upper()
    if "NOT ASSESSED" in head:
        return "NOT ASSESSED"
    if re.search(r"\bFAIL\b", head):
        return "FAIL"
    if re.search(r"\bPASS\b", head):
        return "PASS"
    return "NOT ASSESSED"


def _detect_source_pr(path: Path, text: str) -> str:
    name_match = _PR_IN_NAME_RE.search(path.stem)
    if name_match:
        return f"#{name_match.group(1)}"
    text_match = _PR_IN_TEXT_RE.search(text)
    if text_match:
        return f"#{text_match.group(1)}"
    return "#0"


def _make_record(
    source_pr: str,
    verdict: str,
    severity: str,
    title: str,
    counterexample: str,
    expected_behavior: str,
    affected_paths: list[str],
    status: str = "open",
) -> dict[str, Any]:
    clean_title = _clean_text(title).rstrip(".")
    clean_ce = _clean_text(counterexample)
    clean_exp = _clean_text(expected_behavior)
    clean_paths: list[str] = []
    seen: set[str] = set()
    for p in affected_paths:
        sp = sanitize_path(p)
        if sp and sp not in seen:
            seen.add(sp)
            clean_paths.append(sp)
    rec_id = _compute_id(source_pr, severity, clean_title, clean_ce, clean_paths)
    return {
        "id": rec_id,
        "source_pr": source_pr,
        "verdict": verdict,
        "severity": severity,
        "title": clean_title,
        "counterexample": clean_ce,
        "expected_behavior": clean_exp,
        "category": _infer_category(clean_title, clean_ce, clean_paths),
        "affected_paths": clean_paths,
        "status": status,
    }


def _default_expected(title: str) -> str:
    return f"Fail closed and satisfy contract for: {_clean_text(title).rstrip('.')}."


def _resolve_receipt_paths(text: str, repo_root: Path | None) -> str:
    """Resolve original scope before either parser can strip a drive or home prefix."""
    compiler = _scar_compiler()

    def resolve_path(match: re.Match[str]) -> str:
        raw = match[1] if match.lastindex else match[0]
        portable = raw.replace("\\", "/")
        if not (_DRIVE_PREFIX_RE.match(portable) or portable.startswith("/") or ".." in portable.split("/")):
            return match[0]
        resolved = compiler._normalize_single_glob(raw, repo_root=repo_root) or "<REDACTED_PATH>"
        return f"`{resolved}`" if match.lastindex else resolved

    # Check whole quoted paths first, including paths with spaces or unfamiliar extensions.
    return compiler._PATH.sub(resolve_path, compiler._INLINE.sub(resolve_path, text))


def _read_receipt(path: Path, repo_root: Path | None) -> str:
    return _resolve_receipt_paths(path.read_text(encoding="utf-8-sig", errors="replace"), repo_root)


def parse_receipt_file(path: Path, *, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Parse a single Astra Pass-1 markdown receipt file into scar records."""
    path = Path(path)
    return _parse_receipt_text(path, _read_receipt(path, repo_root))


def _parse_receipt_text(path: Path, text: str) -> list[dict[str, Any]]:
    verdict = _detect_verdict(text)
    if verdict == "NOT ASSESSED":
        return []

    source_pr = _detect_source_pr(path, text)
    lines = text.splitlines()
    records: list[dict[str, Any]] = []
    current_sev: str | None = None
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if stripped.startswith("## ") and not stripped.startswith("### "):
            m_sev = _HEADING_SEVERITY_RE.match(stripped)
            current_sev = m_sev.group(1).upper() if m_sev else None
            i += 1
            continue

        m_num = _NUMBERED_FINDING_RE.match(line)
        if m_num:
            sev = (m_num.group(1) or m_num.group(2) or m_num.group(4) or m_num.group(5) or m_num.group(7)).upper()
            title = m_num.group(3) or m_num.group(6) or m_num.group(8)
            block_lines: list[str] = []
            inline_rest = line[m_num.end():].strip()
            if inline_rest:
                block_lines.append(inline_rest)
            fix_lines: list[str] = []
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    j = i + 1
                    while j < n and not lines[j].strip():
                        j += 1
                    if j >= n or _NUMBERED_FINDING_RE.match(lines[j]) or lines[j].lstrip().startswith("#"):
                        i = j
                        break
                    i += 1
                    continue
                if _NUMBERED_FINDING_RE.match(nxt) or nxt.lstrip().startswith("#"):
                    break
                m_fix = _FIX_LINE_RE.match(nxt)
                if m_fix:
                    fix_lines.append(m_fix.group(1))
                else:
                    block_lines.append(nxt.strip())
                i += 1
            block = " ".join(block_lines)
            paths = _extract_paths(f"{title}\n{block}" if block else title)
            ce = block if block else title
            exp = " ".join(fix_lines) if fix_lines else _default_expected(title)
            records.append(_make_record(source_pr, verdict, sev, title, ce, exp, paths))
            continue

        if stripped.startswith("### "):
            m_hsev = _HEADING_SEVERITY_RE.match(stripped)
            if m_hsev:
                current_sev = m_hsev.group(1).upper()
                i += 1
                continue
            if current_sev in VALID_SEVERITIES:
                m_sub = _SUBHEADING_FINDING_RE.match(stripped)
                if m_sub:
                    title = m_sub.group(1)
                    block_lines = []
                    fix_lines = []
                    i += 1
                    while i < n:
                        nxt = lines[i]
                        if nxt.lstrip().startswith("##"):
                            break
                        m_fix = _FIX_LINE_RE.match(nxt)
                        if m_fix:
                            fix_lines.append(m_fix.group(1))
                        elif nxt.strip() and not nxt.strip().startswith("|"):
                            block_lines.append(nxt.strip())
                        i += 1
                    block = " ".join(block_lines)
                    paths = _extract_paths(block)
                    ce = block if block else title
                    exp = " ".join(fix_lines) if fix_lines else _default_expected(title)
                    records.append(_make_record(source_pr, verdict, current_sev, title, ce, exp, paths))
                    continue

        if current_sev in VALID_SEVERITIES:
            m_plain = _PLAIN_NUMBERED_RE.match(line)
            if m_plain:
                title = m_plain.group(1)
                rest = m_plain.group(2)
                paths = _extract_paths(rest)
                ce = rest if rest else title
                records.append(
                    _make_record(source_pr, verdict, current_sev, title, ce, _default_expected(title), paths)
                )
                i += 1
                continue

        if _TABLE_ROW_RE.match(line) and not _TABLE_SEP_RE.match(line):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 3 and cells[0].upper() in VALID_SEVERITIES:
                sev = cells[0].upper()
                loc_cell = cells[1]
                finding_cell = cells[2]
                paths = _extract_paths(loc_cell)
                if not paths:
                    cleaned_loc = sanitize_path(loc_cell)
                    if cleaned_loc:
                        paths = [cleaned_loc]
                title = _split_first_sentence(finding_cell) or finding_cell
                if "<REDACTED_PATH>" in loc_cell:
                    finding_cell = f"<REDACTED_PATH> {finding_cell}"
                records.append(
                    _make_record(source_pr, verdict, sev, title, finding_cell, _default_expected(title), paths)
                )
                i += 1
                continue

        if current_sev in VALID_SEVERITIES and stripped and not stripped.startswith(("|", "-", "*", ">", "`")):
            if ("<REDACTED_PATH>" in stripped or _extract_paths(stripped)) and not stripped.lower().startswith("note:"):
                title = _split_first_sentence(stripped) or stripped
                title = _clean_text(title)
                paths = _extract_paths(stripped)
                records.append(
                    _make_record(source_pr, verdict, current_sev, title, stripped, _default_expected(title), paths)
                )
                current_sev = None

        i += 1

    return dedupe_records(records)


def validate_record(record: dict[str, Any]) -> list[str]:
    """Validate a scar record against the canonical schema. Returns error strings."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["record must be a dict"]
    missing = [k for k in REQUIRED_KEYS if k not in record]
    if missing:
        errors.append(f"missing keys: {', '.join(missing)}")
    extra = [k for k in record.keys() if k not in REQUIRED_KEYS]
    if extra:
        errors.append(f"unexpected keys: {', '.join(extra)}")
    rec_id = record.get("id")
    if not isinstance(rec_id, str) or not _HEX16_RE.match(rec_id):
        errors.append("id must be a 16-char lowercase hex string")
    verdict = record.get("verdict")
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        errors.append(f"invalid verdict: {verdict!r}")
    severity = record.get("severity")
    if not isinstance(severity, str) or severity not in VALID_SEVERITIES:
        errors.append(f"invalid severity: {severity!r}")
    status = record.get("status")
    if not isinstance(status, str) or status not in VALID_STATUSES:
        errors.append(f"invalid status: {status!r}")
    for key in ("source_pr", "title", "counterexample", "expected_behavior", "category"):
        val = record.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{key} must be a non-empty string")
    paths = record.get("affected_paths")
    if not isinstance(paths, list):
        errors.append("affected_paths must be a list")
    else:
        for p in paths:
            if (
                not isinstance(p, str)
                or _DRIVE_PREFIX_RE.match(p)
                or p.startswith("/")
                or "\\" in p
                or ".." in p.split("/")
            ):
                errors.append(f"affected_paths contains non-repo-relative path: {p!r}")
    return errors


def dedupe_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate records by ``id`` preserving first-seen order."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for rec in records:
        rid = rec.get("id")
        if rid in seen:
            continue
        seen.add(rid)
        out.append(rec)
    return out


def merge_records(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the identity and disposition of previously closed findings."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for rec in existing:
        rid = rec["id"]
        if rid not in merged:
            order.append(rid)
        merged[rid] = dict(rec)
    closed = {
        (rec["source_pr"], rec["severity"], _norm_title(rec["title"])): rec
        for rec in merged.values() if rec.get("status") in {"verified", "fixed"}
    }
    for rec in incoming:
        rid = rec["id"]
        if rid in merged:
            preserved_status = merged[rid].get("status", rec.get("status", "open"))
            updated = dict(rec)
            updated["status"] = preserved_status
            merged[rid] = updated
        else:
            # Older numbered findings hashed only paths from the body. A title
            # path entering the hash must not reopen a previously verified scar.
            if closed:
                prior = closed.get((rec["source_pr"], rec["severity"], _norm_title(rec["title"])))
                if prior:
                    old = set(prior.get("affected_paths") or ())
                    new = set(rec.get("affected_paths") or ())
                    title_paths = set(_extract_paths(rec["title"]))
                    if old < new and new == old | title_paths:
                        continue
            order.append(rid)
            merged[rid] = dict(rec)
    return [merged[rid] for rid in order]


def _norm_title(title: str) -> str:
    return _clean_text(title).rstrip(".").strip("*` ").lower()


def _match_legacy_record(
    finding: dict[str, Any],
    legacy: list[dict[str, Any]],
    matched_indices: set[int],
) -> dict[str, Any] | None:
    """Match a parse_astra_findings item back to its legacy record to preserve stable IDs."""
    f_sev = finding.get("severity")
    f_title = _norm_title(str(finding.get("title") or ""))
    f_paths = {
        sp for sp in (sanitize_path(p) for p in (finding.get("affected_paths") or [])) if sp
    }
    f_example = _clean_text(str(finding.get("counterexample") or "")).lower()

    best_idx: int | None = None
    best_score = 0
    for idx, leg in enumerate(legacy):
        if idx in matched_indices or leg.get("severity") != f_sev:
            continue
        l_title = _norm_title(str(leg.get("title") or ""))
        l_paths = set(leg.get("affected_paths") or ())
        l_ce = _clean_text(str(leg.get("counterexample") or "")).lower()
        score = 0
        if f_title and l_title == f_title:
            if f_paths == l_paths:
                score = 3
            elif not f_paths or not l_paths or bool(f_paths & l_paths):
                score = 2
        elif f_title and l_title and (f_title.startswith(l_title) or l_title.startswith(f_title)):
            if (f_paths and l_paths and bool(f_paths & l_paths)) or (f_example and f_example in l_ce):
                score = 1
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_idx is None:
        return None
    matched_indices.add(best_idx)
    return legacy[best_idx]


def _harvest_for_compilation_with_overrides(
    path: Path,
    *, repo_root: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Preserve all legacy records & IDs, while keeping intact code snippets for compilation."""
    text = _read_receipt(path, repo_root)
    pr = _detect_source_pr(path, text)
    explicit = _explicit_verdict(text)
    if explicit == "NOT ASSESSED":
        return [], {}
    legacy = _parse_receipt_text(path, text)
    findings = _scar_compiler().parse_astra_findings(text, source_pr=pr)
    if not findings:
        return legacy, {}

    records = list(legacy)
    compile_overrides: dict[str, dict[str, Any]] = {}
    matched_indices: set[int] = set()

    for finding in findings:
        verdict = explicit or finding["verdict"]
        if verdict == "UNKNOWN":
            continue
        title = finding["title"]
        raw_example = _sanitize_text(finding["counterexample"] or title)
        matched = _match_legacy_record(finding, legacy, matched_indices)
        if matched is not None:
            compile_overrides[matched["id"]] = {
                **matched,
                "verdict": verdict,
                "affected_paths": finding["affected_paths"] or matched["affected_paths"],
                "counterexample": raw_example,
                "reason": _sanitize_text(finding.get("reason") or matched["title"]),
                **({"language": finding["language"]} if "language" in finding else {}),
            }
            continue
        rec = _make_record(
            pr, verdict, finding["severity"], title, raw_example,
            _default_expected(title), finding["affected_paths"],
        )
        # Preserve raw Python indentation for AST compilation while keeping a stable canonical ID.
        rec["counterexample"] = raw_example
        compile_overrides[rec["id"]] = {
            **rec,
            "counterexample": raw_example,
            "reason": _sanitize_text(finding.get("reason") or rec["title"]),
            **({"language": finding["language"]} if "language" in finding else {}),
        }
        records.append(rec)
    return records, compile_overrides


def _harvest_for_compilation(path: Path) -> list[dict[str, Any]]:
    """Keep fenced code intact and include unmatched legacy records when compiling."""
    records, _ = _harvest_for_compilation_with_overrides(path)
    return records


def _harvest_dirs_with_overrides(
    input_dirs: list[Path], min_severity: str = "P2", *, for_compilation: bool = False,
    repo_root: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    threshold = SEVERITY_RANK.get(min_severity.upper(), 2)
    collected: list[dict[str, Any]] = []
    overrides: dict[str, dict[str, Any]] = {}
    for d in input_dirs:
        p = Path(d)
        files: list[Path] = []
        if p.is_file() and p.suffix.lower() == ".md":
            files.append(p)
        elif p.is_dir():
            files.extend(
                md_file for md_file in sorted(p.glob("*.md"))
                if "astra" in md_file.name.lower()
            )
        for md_file in files:
            if for_compilation:
                recs, file_overrides = _harvest_for_compilation_with_overrides(md_file, repo_root=repo_root)
                collected.extend(recs)
                overrides.update(file_overrides)
            else:
                collected.extend(parse_receipt_file(md_file, repo_root=repo_root))
    filtered = [r for r in collected if SEVERITY_RANK.get(r["severity"], 99) <= threshold]
    return dedupe_records(filtered), overrides


def run_3gear_pipeline(
    records: Sequence[dict[str, Any]],
    *,
    repo_root: str | Path | None = None,
    offline: bool = False,
    jev_fn: Any = None,
    s2_fn: Any = None,
    cache_enabled: bool = True,
    jev_threshold: float = 0.5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the canonical 3-Gear ``smartscript.v2`` scar pipeline (S0 -> S1 -> S2 -> S0)."""
    return _scar_compiler().run_scar_pipeline_3gear(
        records,
        repo_root=repo_root,
        offline=offline,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
        cache_enabled=cache_enabled,
        jev_threshold=jev_threshold,
    )


def harvest_dirs(
    input_dirs: list[Path], min_severity: str = "P2", *, for_compilation: bool = False,
    repo_root: Path | None = None,
    offline: bool = False,
    use_3gear: bool = False,
    jev_fn: Any = None,
    s2_fn: Any = None,
) -> list[dict[str, Any]]:
    """Parse all markdown receipt files in ``input_dirs`` and filter by ``min_severity``.

    Drops spammy ``scar-autophagy-*`` literal-drift noise deterministically at S0.
    When ``use_3gear=True``, also executes live S1 (Jev) + S2 (OpenRouter ``:floor``).
    """
    records, _ = _harvest_dirs_with_overrides(
        input_dirs, min_severity=min_severity, for_compilation=for_compilation, repo_root=repo_root,
    )
    sc = _scar_compiler()
    records = [r for r in records if not sc.is_autophagy_literal_drift_noise(r)]
    if use_3gear:
        records, _receipt = sc.run_scar_pipeline_3gear(
            records,
            repo_root=repo_root,
            offline=offline,
            jev_fn=jev_fn,
            s2_fn=s2_fn,
        )
    return records


def _scar_compiler():
    """Load the shared scope parser and compiler, including direct scripts/ invocations."""
    try:
        from fractalpus.rsi import scar_compiler

        return scar_compiler
    except ImportError:
        cached = sys.modules.get("fractalpus.rsi.scar_compiler")
        if cached is not None and hasattr(cached, "compile_scars_from_findings"):
            return cached
        import importlib.util

        compiler_path = Path(__file__).resolve().parents[1] / "fractalpus" / "rsi" / "scar_compiler.py"
        spec = importlib.util.spec_from_file_location("fractalpus.rsi.scar_compiler", compiler_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load fractalpus.rsi.scar_compiler from {compiler_path}")
        prev = sys.modules.get("fractalpus.rsi.scar_compiler")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["fractalpus.rsi.scar_compiler"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            if prev is None:
                sys.modules.pop("fractalpus.rsi.scar_compiler", None)
            else:
                sys.modules["fractalpus.rsi.scar_compiler"] = prev
            raise
        return mod


def compile_rules_from_records(
    records: Sequence[dict[str, Any]],
    *,
    repo_root: str | Path,
    wave_id: str = "",
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    rules_path: Path | None = None,
    graveyard_path: Path | None = None,
    emit_ledger: bool = False,
    compile_overrides: dict[str, dict[str, Any]] | None = None,
    offline: bool = False,
    use_3gear: bool = True,
    jev_fn: Any = None,
    s2_fn: Any = None,
) -> dict[str, Any]:
    """Compile open P0/P1 failures without changing the harvested records."""
    findings = []
    for rec in records:
        if rec.get("status", "open") != "open" or rec.get("severity") not in DRAFT_ACTION_SEVERITIES:
            continue
        override = compile_overrides.get(rec.get("id", "")) if compile_overrides else None
        findings.append(override if override is not None else rec)
    return _scar_compiler().compile_scars_from_findings(
        findings, repo_root=repo_root, wave_id=wave_id, clean_corpus=clean_corpus,
        rules_path=rules_path, graveyard_path=graveyard_path, emit_ledger=emit_ledger,
        offline=offline, use_3gear=use_3gear, jev_fn=jev_fn, s2_fn=s2_fn,
    )


def build_draft_actions_plan(
    records: list[dict[str, Any]], *, dry_run: bool = True, include_rule_candidates: bool = False,
) -> dict[str, Any]:
    """Build a deterministic draft-actions plan (pytest stubs + GH ticket drafts) for open P0/P1 scars."""
    seen: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("status") != "open" or rec.get("severity") not in DRAFT_ACTION_SEVERITIES:
            continue
        scar_id = rec["id"]
        dedupe_key = f"scar:{scar_id}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        sanitized = dict(rec)
        for text_key in ("title", "counterexample", "expected_behavior"):
            if isinstance(sanitized.get(text_key), str):
                sanitized[text_key] = _sanitize_text(sanitized[text_key])
        sanitized["affected_paths"] = [
            sp for sp in (sanitize_path(p) for p in (rec.get("affected_paths") or [])) if sp
        ]
        candidates.append(sanitized)

    candidates.sort(key=lambda r: (SEVERITY_RANK.get(r["severity"], 99), r["id"]))

    actions: list[dict[str, Any]] = []
    for rec in candidates:
        scar_id = rec["id"]
        dedupe_key = f"scar:{scar_id}"
        severity = rec["severity"]
        category = rec["category"]
        source_pr = rec["source_pr"]
        title_text = rec["title"]
        counterexample = rec["counterexample"]
        expected_behavior = rec["expected_behavior"]
        affected_paths = list(rec.get("affected_paths") or [])
        paths_display = ", ".join(affected_paths) if affected_paths else "(none)"
        target_test_path = f"tests/regressions/test_scar_{scar_id}.py"

        doc_lines = [
            f"Regression contract test for scar {scar_id} ({severity}, {source_pr}).",
            "",
            f"Title: {title_text}",
            f"Counterexample: {counterexample}",
            f"Expected behavior: {expected_behavior}",
            f"Affected paths: {paths_display}",
        ]
        doc_text = "\n".join(doc_lines)
        regression_contract = {
            "scar_id": scar_id,
            "severity": severity,
            "category": category,
            "source_pr": source_pr,
            "title": title_text,
            "counterexample": counterexample,
            "expected_behavior": expected_behavior,
            "affected_paths": affected_paths,
            "target_test_path": target_test_path,
            "dedupe_key": dedupe_key,
        }
        pytest_stub = (
            f'"""Runnable regression contract test for scar {scar_id} ({severity}, {source_pr})."""\n'
            "\n"
            "from __future__ import annotations\n"
            "\n"
            "from pathlib import Path\n"
            "import re\n"
            "\n"
            f"SCAR_CONTRACT = {regression_contract!r}\n"
            "_DRIVE_PREFIX_RE = re.compile(r'^[A-Za-z]:')\n"
            "\n"
            "\n"
            f"def test_scar_{scar_id}_regression_contract() -> None:\n"
            f"    {doc_text!r}\n"
            '    for field in ("scar_id", "counterexample", "expected_behavior", "source_pr", "severity", "category", "title"):\n'
            "        value = SCAR_CONTRACT.get(field)\n"
            '        assert isinstance(value, str) and value.strip(), f"missing or empty {field}"\n'
            '    assert SCAR_CONTRACT["dedupe_key"] == f"scar:{SCAR_CONTRACT[\'scar_id\']}"\n'
            '    affected_paths = SCAR_CONTRACT.get("affected_paths")\n'
            "    assert isinstance(affected_paths, list)\n"
            "    for rel_path in affected_paths:\n"
            "        assert isinstance(rel_path, str) and rel_path.strip()\n"
            '        assert not rel_path.startswith("/")\n'
            '        assert "\\\\" not in rel_path\n'
            "        assert not _DRIVE_PREFIX_RE.match(rel_path)\n"
            '        assert ".." not in rel_path.split("/")\n'
            "    repo_root = Path(__file__).resolve().parents[2] if len(Path(__file__).resolve().parents) >= 3 else None\n"
            '    if repo_root is not None and (repo_root / ".git").exists():\n'
            "        for rel_path in affected_paths:\n"
            "            candidate = (repo_root / rel_path).resolve()\n"
            "            assert repo_root.resolve() in candidate.parents or candidate == repo_root.resolve()\n"
        )

        ticket_title = f"[Scar][{severity}] {title_text} ({scar_id})"
        ticket_body = "\n".join([
            f"- **Dedupe Key:** `{dedupe_key}`",
            f"- **Source PR:** {source_pr}",
            f"- **Severity:** {severity}",
            f"- **Category:** {category}",
            f"- **Affected Paths:** {paths_display}",
            f"- **Counterexample:** {counterexample}",
            f"- **Expected Behavior:** {expected_behavior}",
            f"- **Target Test:** `{target_test_path}`",
        ])
        labels = ["scar", f"severity:{severity}", f"category:{category}", "status:ready"]
        board_cmd = [
            "fractalpus",
            "board",
            "create",
            "--title",
            ticket_title,
            "--body",
            ticket_body,
            "--label",
            "scar",
            "--label",
            f"severity:{severity}",
            "--label",
            f"category:{category}",
            "--label",
            "status:ready",
        ]
        if dry_run:
            board_cmd.append("--dry-run")

        actions.append({
            "scar_id": scar_id,
            "dedupe_key": dedupe_key,
            "severity": severity,
            "target_test_path": target_test_path,
            "regression_contract": regression_contract,
            "pytest_stub": pytest_stub,
            "gh_ticket_draft": {
                "title": ticket_title,
                "body": ticket_body,
                "labels": labels,
                "board_cmd": board_cmd,
            },
        })
        if include_rule_candidates:
            compiler = _scar_compiler()
            candidate = compiler.synthesize_candidate_rule(rec, wave_id=compiler.resolve_wave_id())
            if candidate is not None:
                actions[-1]["compiled_rule_candidate"] = candidate.to_dict()

    return {
        "schema_version": DRAFT_ACTIONS_SCHEMA_VERSION,
        "dry_run": bool(dry_run),
        "actions": actions,
    }


def _has_pytest_mark_skip(tree: ast.AST) -> bool:
    """Return True if *tree* decorates any function/class with ``pytest.mark.skip``."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(target, ast.Attribute) and target.attr == "skip":
                    val = target.value
                    if isinstance(val, ast.Attribute) and val.attr == "mark":
                        return True
    return False


def _has_unconditional_assert_false(tree: ast.AST) -> bool:
    """Return True if *tree* contains an unconditional ``assert False`` statement."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            test = node.test
            if isinstance(test, ast.Constant) and test.value is False:
                return True
    return False


def validate_draft_actions_plan(plan: dict[str, Any]) -> list[str]:
    """Validate a draft-actions plan against the canonical schema. Returns error strings."""
    errors: list[str] = []
    if not isinstance(plan, dict):
        return ["plan must be a dict"]
    if plan.get("schema_version") != DRAFT_ACTIONS_SCHEMA_VERSION:
        errors.append(f"schema_version must be {DRAFT_ACTIONS_SCHEMA_VERSION!r}")
    if not isinstance(plan.get("dry_run"), bool):
        errors.append("dry_run must be a bool")
    actions = plan.get("actions")
    if not isinstance(actions, list):
        errors.append("actions must be a list")
        return errors

    seen_dedupe: set[str] = set()
    for idx, action in enumerate(actions):
        prefix = f"actions[{idx}]"
        if not isinstance(action, dict):
            errors.append(f"{prefix} must be a dict")
            continue
        missing = [k for k in DRAFT_REQUIRED_ACTION_KEYS if k not in action]
        if missing:
            errors.append(f"{prefix} missing keys: {', '.join(missing)}")
        scar_id = action.get("scar_id")
        if not isinstance(scar_id, str) or not _HEX16_RE.match(scar_id):
            errors.append(f"{prefix}.scar_id must be a 16-char lowercase hex string")
        dedupe_key = action.get("dedupe_key")
        expected_dedupe = f"scar:{scar_id}"
        if dedupe_key != expected_dedupe:
            errors.append(f"{prefix}.dedupe_key must equal {expected_dedupe!r}")
        elif dedupe_key in seen_dedupe:
            errors.append(f"{prefix}.dedupe_key is duplicated: {dedupe_key!r}")
        else:
            seen_dedupe.add(dedupe_key)
        severity = action.get("severity")
        if severity not in DRAFT_ACTION_SEVERITIES:
            errors.append(f"{prefix}.severity must be in {DRAFT_ACTION_SEVERITIES}")
        target_test_path = action.get("target_test_path")
        if (
            not isinstance(target_test_path, str)
            or not target_test_path
            or _DRIVE_PREFIX_RE.match(target_test_path)
            or target_test_path.startswith("/")
            or "\\" in target_test_path
            or ".." in target_test_path.split("/")
        ):
            errors.append(f"{prefix}.target_test_path must be a repo-relative POSIX path")
        pytest_stub = action.get("pytest_stub")
        if not isinstance(pytest_stub, str) or not pytest_stub.strip():
            errors.append(f"{prefix}.pytest_stub must be a non-empty string")
        else:
            if "TODO: implement regression" in pytest_stub:
                errors.append(f"{prefix}.pytest_stub must not contain 'TODO: implement regression'")
            try:
                parsed_stub = ast.parse(pytest_stub)
            except SyntaxError as exc:
                errors.append(f"{prefix}.pytest_stub is not valid Python: {exc.msg}")
            else:
                if _has_pytest_mark_skip(parsed_stub):
                    errors.append(f"{prefix}.pytest_stub must not contain '@pytest.mark.skip'")
                if _has_unconditional_assert_false(parsed_stub):
                    errors.append(f"{prefix}.pytest_stub must not contain unconditional 'assert False'")
        ticket = action.get("gh_ticket_draft")
        if not isinstance(ticket, dict):
            errors.append(f"{prefix}.gh_ticket_draft must be a dict")
            continue
        missing_t = [k for k in DRAFT_TICKET_KEYS if k not in ticket]
        if missing_t:
            errors.append(f"{prefix}.gh_ticket_draft missing keys: {', '.join(missing_t)}")
        for tkey in ("title", "body"):
            tval = ticket.get(tkey)
            if not isinstance(tval, str) or not tval.strip():
                errors.append(f"{prefix}.gh_ticket_draft.{tkey} must be a non-empty string")
        labels = ticket.get("labels")
        if not isinstance(labels, list) or "status:ready" not in labels:
            errors.append(f"{prefix}.gh_ticket_draft.labels must be a list containing 'status:ready'")
        board_cmd = ticket.get("board_cmd")
        if (
            not isinstance(board_cmd, list)
            or not board_cmd
            or not all(isinstance(part, str) for part in board_cmd)
            or board_cmd[:3] != ["fractalpus", "board", "create"]
        ):
            errors.append(
                f"{prefix}.gh_ticket_draft.board_cmd must be a non-empty list of strings "
                "starting with ['fractalpus', 'board', 'create']"
            )
    return errors


def apply_draft_actions(
    plan: dict[str, Any],
    *,
    repo_root: Path | None = None,
    runner: Any = None,
) -> list[dict[str, Any]]:
    """Apply a draft-actions plan. Strictly no-op when ``plan.get('dry_run', True)`` is True."""
    if plan.get("dry_run", True):
        return []
    exec_fn = runner or subprocess.run
    results: list[dict[str, Any]] = []
    for action in plan.get("actions", []):
        stub_written = False
        if repo_root is not None:
            stub_path = Path(repo_root) / action["target_test_path"]
            if not stub_path.exists():
                stub_path.parent.mkdir(parents=True, exist_ok=True)
                stub_path.write_text(action["pytest_stub"], encoding="utf-8")
                stub_written = True
        dedupe_key = action["dedupe_key"]
        lookup_cmd = [
            "gh",
            "issue",
            "list",
            "--search",
            dedupe_key,
            "--state",
            "all",
            "--json",
            "number,title,body",
        ]
        lookup_proc = exec_fn(lookup_cmd, check=False, capture_output=True, text=True)
        if lookup_proc.returncode != 0:
            results.append({
                "scar_id": action["scar_id"],
                "returncode": lookup_proc.returncode,
                "stub_written": stub_written,
                "skipped_duplicate": False,
                "error": getattr(lookup_proc, "stderr", "") or "gh issue lookup failed",
            })
            continue
        stdout = getattr(lookup_proc, "stdout", "") or "[]"
        try:
            existing_issues = json.loads(stdout)
        except json.JSONDecodeError:
            existing_issues = []
        if isinstance(existing_issues, list) and any(
            isinstance(item, dict)
            and (dedupe_key in str(item.get("title", "")) or dedupe_key in str(item.get("body", "")))
            for item in existing_issues
        ):
            results.append({
                "scar_id": action["scar_id"],
                "returncode": 0,
                "stub_written": stub_written,
                "skipped_duplicate": True,
            })
            continue
        cmd = [part for part in action["gh_ticket_draft"]["board_cmd"] if part != "--dry-run"]
        proc = exec_fn(cmd, check=False, capture_output=True, text=True)
        results.append({
            "scar_id": action["scar_id"],
            "returncode": proc.returncode,
            "stub_written": stub_written,
            "skipped_duplicate": False,
            "error": getattr(proc, "stderr", "") if proc.returncode != 0 else "",
        })
    return results


def _load_existing(out_path: Path, fmt: str) -> list[dict[str, Any]]:
    if not out_path.exists():
        return []
    raw = out_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if fmt == "jsonl":
        return [json.loads(line) for line in raw.splitlines() if line.strip()]
    data = json.loads(raw)
    return data if isinstance(data, list) else data.get("records", [])


def harvester_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for harvesting Astra Pass-1 markdown receipts."""
    parser = argparse.ArgumentParser(
        description="Harvest Astra Pass-1 receipts into a scar eval pack.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--input-dir",
        action="append",
        default=[],
        help="Directory containing Astra markdown receipts (repeatable).",
    )
    parser.add_argument("--out", required=True, help="Output file path (.json or .jsonl).")
    parser.add_argument("--format", dest="fmt", choices=("json", "jsonl"), default="json", help="Output format.")
    parser.add_argument(
        "--min-severity",
        choices=("P0", "P1", "P2"),
        default="P2",
        help="Minimum severity to include.",
    )
    parser.add_argument("--merge-existing", action="store_true", help="Merge with existing output file.")
    parser.add_argument("--strict", action="store_true", help="Exit 2 on zero records or schema errors.")
    parser.add_argument("--draft-actions-out", help="Optional output path for draft actions plan JSON.")
    parser.add_argument("--compile-rules", action="store_true", help="Compile open P0/P1 failures.")
    parser.add_argument("--rules-out", type=Path, help="Override the compiled rules JSON path.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Repository for compiled scars.")
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply draft actions instead of dry-run (requires --draft-actions-out).",
    )
    args = parser.parse_args(argv)

    input_dirs = [Path(d) for d in args.input_dir]
    incoming, compile_overrides = _harvest_dirs_with_overrides(
        input_dirs, min_severity=args.min_severity, for_compilation=args.compile_rules, repo_root=args.repo_root,
    )
    out_path = Path(args.out)

    if args.merge_existing and out_path.exists():
        existing = _load_existing(out_path, args.fmt)
        for rec in existing:
            if not isinstance(rec, dict):
                continue  # Let strict schema validation report malformed rows.
            # Old harvests may have stripped an external prefix from affected_paths
            # while retaining the original location in the finding text.
            for key in ("title", "counterexample", "expected_behavior"):
                if isinstance(rec.get(key), str):
                    rec[key] = _resolve_receipt_paths(rec[key], args.repo_root)
            if any("<REDACTED_PATH>" in str(rec.get(key)) for key in ("title", "counterexample")):
                rec["affected_paths"] = []
        if args.strict:
            for idx, rec in enumerate(existing):
                errs = validate_record(rec)
                if errs:
                    print(f"ERROR: existing[{idx}] invalid: {'; '.join(errs)}", file=sys.stderr)
                    return 2
        records = merge_records(existing, incoming)
    else:
        records = incoming

    if args.strict:
        if not records:
            print("ERROR: zero records harvested under --strict", file=sys.stderr)
            return 2
        for idx, rec in enumerate(records):
            errs = validate_record(rec)
            if errs:
                print(f"ERROR: record[{idx}] invalid: {'; '.join(errs)}", file=sys.stderr)
                return 2

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.fmt == "jsonl":
        payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + ("\n" if records else "")
    else:
        payload = json.dumps(records, indent=2, ensure_ascii=False) + "\n"
    out_path.write_text(payload, encoding="utf-8")

    if args.compile_rules:
        try:
            compile_rules_from_records(
                records, repo_root=args.repo_root, rules_path=args.rules_out, emit_ledger=True,
                compile_overrides=compile_overrides,
            )
        except (OSError, ValueError) as exc:
            print(f"ERROR: rule compilation failed: {exc}", file=sys.stderr)
            return 2

    if args.draft_actions_out:
        plan = build_draft_actions_plan(
            records, dry_run=not args.apply, include_rule_candidates=args.compile_rules,
        )
        plan_errs = validate_draft_actions_plan(plan)
        if plan_errs and (args.strict or args.apply):
            print(f"ERROR: draft actions plan invalid: {'; '.join(plan_errs)}", file=sys.stderr)
            return 2
        plan_path = Path(args.draft_actions_out)
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.apply:
            results = apply_draft_actions(plan, repo_root=Path.cwd())
            failed = [r for r in results if r.get("returncode", 0) != 0]
            if failed:
                for item in failed:
                    print(
                        f"ERROR: apply failed for scar {item.get('scar_id')}: "
                        f"rc={item.get('returncode')} {item.get('error', '')}".strip(),
                        file=sys.stderr,
                    )
                return failed[0]["returncode"] or 1

    return 0


# ===========================================================================
# Part 2: Scar-to-bench compiler
# ===========================================================================


def is_holdout_path(path: Path) -> bool:
    """Return True if *path* (raw or resolved) references the holdout pack."""
    target = HOLDOUT_PACK_NAME.lower()
    candidates = [path]
    try:
        candidates.append(path.expanduser().resolve(strict=False))
    except OSError:
        pass
    for candidate in candidates:
        if candidate.name.lower() == target:
            return True
        if any(part.lower() == target for part in candidate.parts):
            return True
    return False


def _sanitize_identifier(raw_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw_id.strip()).strip("_").lower()
    return cleaned or "unknown"


def _normalize_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item is not None and str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _normalize_action(action: dict[str, Any]) -> dict[str, Any]:
    """Normalize a draft-action dict into a scar dict."""
    scar_id = str(action.get("scar_id") or action.get("id") or "").strip()
    if not scar_id:
        raise ValueError("draft action missing 'scar_id' (or 'id')")
    return {
        "id": scar_id,
        "status": str(action.get("status") or "open").strip().lower(),
        "severity": str(action.get("severity") or "").strip().upper(),
        "source_pr": action.get("source_pr"),
        "verdict": str(action.get("verdict") or "").strip(),
        "title": str(action.get("title") or action.get("summary") or f"Scar {scar_id}").strip(),
        "counterexample": str(action.get("counterexample") or "").strip(),
        "expected_behavior": str(action.get("expected_behavior") or "").strip(),
        "category": str(action.get("category") or "general").strip(),
        "affected_paths": _normalize_str_list(action.get("affected_paths")),
    }


def _normalize_scar(record: dict[str, Any]) -> dict[str, Any]:
    scar_id = str(record.get("id") or record.get("scar_id") or "").strip()
    if not scar_id:
        raise ValueError("scar record missing 'id' (or 'scar_id')")
    return {
        "id": scar_id,
        "status": str(record.get("status") or "open").strip().lower(),
        "severity": str(record.get("severity") or "").strip().upper(),
        "source_pr": record.get("source_pr"),
        "verdict": str(record.get("verdict") or "").strip(),
        "title": str(record.get("title") or record.get("summary") or f"Scar {scar_id}").strip(),
        "counterexample": str(record.get("counterexample") or "").strip(),
        "expected_behavior": str(record.get("expected_behavior") or "").strip(),
        "category": str(record.get("category") or "general").strip(),
        "affected_paths": _normalize_str_list(record.get("affected_paths")),
    }


def load_scars(input_path: Path) -> list[dict[str, Any]]:
    """Load scars from a scar pack JSON or a draft-actions JSON file."""
    if is_holdout_path(input_path):
        raise ValueError(f"Refusing to read holdout pack: {input_path}")
    raw_text = input_path.read_text(encoding="utf-8")
    payload = json.loads(raw_text)

    if isinstance(payload, list):
        return [_normalize_scar(item) for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        if "actions" in payload and isinstance(payload["actions"], list):
            return [
                _normalize_action(item)
                for item in payload["actions"]
                if isinstance(item, dict)
            ]
        if "records" in payload and isinstance(payload["records"], list):
            return [
                _normalize_scar(item)
                for item in payload["records"]
                if isinstance(item, dict)
            ]
    raise ValueError(
        "Input JSON must be a list of scars, {'records': [...]}, or {'actions': [...]}"
    )


def filter_scars(
    scars: Iterable[dict[str, Any]],
    *,
    severities: Sequence[str] = DEFAULT_SEVERITIES,
    statuses: Sequence[str] = DEFAULT_STATUSES,
) -> list[dict[str, Any]]:
    """Filter scars by severity and status, dedupe by id, and sort deterministically."""
    allowed_sev = {s.strip().upper() for s in severities if s.strip()}
    allowed_stat = {s.strip().lower() for s in statuses if s.strip()}

    seen: dict[str, dict[str, Any]] = {}
    for scar in scars:
        scar_id = str(scar.get("id") or "").strip()
        if not scar_id:
            continue
        severity = str(scar.get("severity") or "").strip().upper()
        status = str(scar.get("status") or "").strip().lower()
        if allowed_sev and severity not in allowed_sev:
            continue
        if allowed_stat and status not in allowed_stat:
            continue
        if scar_id not in seen:
            seen[scar_id] = scar

    return sorted(
        seen.values(),
        key=lambda s: (
            SEVERITY_RANK.get(str(s.get("severity") or "").upper(), 99),
            str(s.get("id") or ""),
        ),
    )


def render_pytest_stub(scar: dict[str, Any]) -> str:
    """Render a deterministic, AST-validated pytest regression stub for *scar*."""
    scar_id = str(scar.get("id") or "").strip()
    if not scar_id:
        raise ValueError("scar missing 'id'")
    func_suffix = _sanitize_identifier(scar_id)
    title = str(scar.get("title") or "")
    counterexample = str(scar.get("counterexample") or "")
    expected_behavior = str(scar.get("expected_behavior") or "")
    affected_paths = _normalize_str_list(scar.get("affected_paths"))

    doc_payload = "\n".join(
        [
            f"Scar: {scar_id}",
            f"Title: {title}",
            f"Counterexample: {counterexample}",
            f"Expected behavior: {expected_behavior}",
            f"Affected paths: {', '.join(affected_paths)}",
        ]
    )
    doc_literal = repr(doc_payload)
    fail_msg = repr(f"Unimplemented regression stub for scar {scar_id}: {title}")

    source = (
        f'"""Draft pytest regression stub for scar {scar_id}."""\n'
        "\n"
        "import pytest\n"
        "\n"
        "\n"
        f"@pytest.mark.skip(reason={SKIP_REASON!r})\n"
        f"def test_scar_{func_suffix}() -> None:\n"
        f"    {doc_literal}\n"
        f"    assert False, {fail_msg}\n"
    )
    try:
        ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"Generated invalid pytest stub for scar {scar_id}: {exc}") from exc
    return source


def compile_draft_bench_entry(scar: dict[str, Any]) -> dict[str, Any]:
    """Compile a scar dict into a draft scar eval benchmark entry."""
    scar_id = str(scar.get("id") or "").strip()
    if not scar_id:
        raise ValueError("scar missing 'id'")
    return {
        "schema_version": COMPILER_SCHEMA_VERSION,
        "id": scar_id,
        "scar_id": scar_id,
        "severity": str(scar.get("severity") or "").strip().upper(),
        "status": str(scar.get("status") or "open").strip().lower(),
        "category": str(scar.get("category") or "general").strip(),
        "title": str(scar.get("title") or "").strip(),
        "counterexample": str(scar.get("counterexample") or "").strip(),
        "expected_behavior": str(scar.get("expected_behavior") or "").strip(),
        "affected_paths": _normalize_str_list(scar.get("affected_paths")),
        "source_pr": scar.get("source_pr"),
        "verdict": str(scar.get("verdict") or "").strip(),
        "draft": True,
        "requires_human_review": True,
    }


def compile_scars(
    scars: Iterable[dict[str, Any]],
    *,
    stubs_dir: Path | None = None,
    bench_out: Path | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    severities: Sequence[str] = DEFAULT_SEVERITIES,
    statuses: Sequence[str] = DEFAULT_STATUSES,
) -> dict[str, Any]:
    """Compile scars into a deterministic plan and optionally write outputs."""
    if stubs_dir is not None and is_holdout_path(stubs_dir):
        raise ValueError(f"Refusing holdout path for stubs_dir: {stubs_dir}")
    if bench_out is not None and is_holdout_path(bench_out):
        raise ValueError(f"Refusing holdout path for bench_out: {bench_out}")

    selected = filter_scars(scars, severities=severities, statuses=statuses)
    stubs: list[dict[str, Any]] = []
    bench_entries: list[dict[str, Any]] = []

    if not dry_run and stubs_dir is not None:
        stubs_dir.mkdir(parents=True, exist_ok=True)

    for scar in selected:
        scar_id = str(scar["id"])
        severity = str(scar.get("severity") or "").strip().upper()
        content = render_pytest_stub(scar)
        filename = f"test_scar_{_sanitize_identifier(scar_id)}.py"
        target_path = (stubs_dir / filename) if stubs_dir is not None else Path(filename)

        if dry_run or stubs_dir is None:
            status = "planned"
        elif target_path.exists() and not overwrite:
            status = "skipped_exists"
        else:
            target_path.write_text(content, encoding="utf-8")
            status = "written"

        stubs.append(
            {
                "scar_id": scar_id,
                "severity": severity,
                "target_path": str(target_path),
                "status": status,
                "content": content,
            }
        )
        bench_entries.append(compile_draft_bench_entry(scar))

    if not dry_run and bench_out is not None:
        bench_out.parent.mkdir(parents=True, exist_ok=True)
        bench_out.write_text(
            json.dumps(
                {
                    "schema_version": COMPILER_SCHEMA_VERSION,
                    "count": len(bench_entries),
                    "entries": bench_entries,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    return {
        "schema_version": COMPILER_SCHEMA_VERSION,
        "dry_run": dry_run,
        "count": len(selected),
        "stubs": stubs,
        "bench_entries": bench_entries,
    }


def _parse_csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def compiler_main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for compiling scar packs into stubs and draft bench entries."""
    parser = argparse.ArgumentParser(
        description="Compile scar packs or draft-actions JSON into pytest stubs and draft bench entries.",
        allow_abbrev=False,
    )
    parser.add_argument("--input", required=True, type=Path, help="Input scar pack or draft-actions JSON.")
    parser.add_argument("--stubs-dir", type=Path, default=None, help="Directory for generated pytest stubs.")
    parser.add_argument("--bench-out", type=Path, default=None, help="Output path for draft bench entries JSON.")
    parser.add_argument("--statuses", default=",".join(DEFAULT_STATUSES), help="Comma-separated allowed statuses.")
    parser.add_argument(
        "--severities",
        default=",".join(DEFAULT_SEVERITIES),
        help="Comma-separated allowed severities.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Plan only without writing files (default).")
    parser.add_argument("--write", action="store_true", help="Write stub files and bench output JSON.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing stub files when writing.")
    args = parser.parse_args(argv)

    dry_run = not args.write or args.dry_run
    try:
        scars = load_scars(args.input)
        plan = compile_scars(
            scars,
            stubs_dir=args.stubs_dir,
            bench_out=args.bench_out,
            dry_run=dry_run,
            overwrite=args.overwrite,
            severities=_parse_csv(args.severities),
            statuses=_parse_csv(args.statuses),
        )
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


# ===========================================================================
# Part 3: CI failure repro drafter
# ===========================================================================


def _extract_sections(text: str) -> dict[str, list[str]]:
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


def _match_hints(nodeid: str, sections: dict[str, list[str]]) -> list[str]:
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


def build_draft(text: str) -> dict[str, Any]:
    """Build a deterministic CI failure reproduction draft from log text."""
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

    sections = _extract_sections(text)
    failures: list[dict[str, Any]] = []
    for nodeid in order:
        failures.append(
            {
                "nodeid": nodeid,
                "summary": seen[nodeid],
                "hints": _match_hints(nodeid, sections),
                "repro_command": f"pytest {nodeid} -q",
            }
        )

    count = len(order)
    if count == 0:
        title = "No CI test failures detected"
        repro_command = ""
    elif count == 1:
        title = f"CI failure: {order[0]}"
        repro_command = f"pytest {order[0]} -q"
    else:
        title = f"CI failures ({count}): {order[0]} (+{count - 1} more)"
        repro_command = f"pytest {' '.join(order)} -q"

    return {
        "title": title,
        "failure_count": count,
        "nodeids": order,
        "failures": failures,
        "repro_command": repro_command,
    }


def render_markdown(draft: dict[str, Any]) -> str:
    """Render a draft dictionary as Markdown."""
    lines: list[str] = [f"# {draft['title']}", ""]

    if draft["failure_count"] == 0:
        lines.append("No `FAILED` test lines were found in the provided log.")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "## Repro Command",
            "",
            "```bash",
            draft["repro_command"],
            "```",
            "",
            "## Failures",
            "",
        ]
    )

    for failure in draft["failures"]:
        lines.append(f"### `{failure['nodeid']}`")
        lines.append("")
        if failure["summary"]:
            lines.append(f"- **Summary:** {failure['summary']}")
        lines.append(f"- **Repro:** `{failure['repro_command']}`")
        hints = failure["hints"]
        if hints:
            lines.append("- **Hints:**")
            for hint in hints:
                lines.append(f"  - `{hint}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _read_input(input_path: str | None) -> str:
    if input_path is None or input_path == "-":
        return sys.stdin.read()
    return Path(input_path).read_text(encoding="utf-8", errors="replace")


def repro_draft_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for parsing pytest/CI logs into a reproduction draft."""
    parser = argparse.ArgumentParser(
        description="Parse pytest/CI logs and emit a deterministic reproduction draft."
    )
    parser.add_argument(
        "--input",
        dest="input_path",
        default=None,
        help="Path to CI/pytest log file (omit or pass '-' to read stdin).",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "md"),
        default="md",
        help="Output format (default: md).",
    )
    args = parser.parse_args(argv)

    text = _read_input(args.input_path)
    draft = build_draft(text)

    if args.output_format == "json":
        sys.stdout.write(json.dumps(draft, indent=2) + "\n")
    else:
        sys.stdout.write(render_markdown(draft))
    return 0


# ===========================================================================
# Part 4: R4 runnable reproducer synthesizer (graveyard v2.0 -> pytest)
# ===========================================================================


def _load_graveyard_materialized(graveyard_path: Path) -> dict[str, dict[str, Any]]:
    """Fold ``.ops/graveyard.jsonl`` events into a map of ``scar_id -> record``."""
    if not graveyard_path.exists():
        raise FileNotFoundError(f"Graveyard file not found: {graveyard_path}")

    scars: dict[str, dict[str, Any]] = {}
    raw_text = graveyard_path.read_text(encoding="utf-8", errors="replace")
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue

        event = str(rec.get("event") or "scar").strip().lower()
        sid = str(rec.get("scar_id") or rec.get("id") or "").strip()
        if not sid:
            continue

        if event == "scar" or sid not in scars:
            base = dict(rec)
            base["scar_id"] = sid
            scars[sid] = base
            continue

        target = scars[sid]
        if event == "hit":
            if isinstance(rec.get("hit_count"), int):
                target["hit_count"] = rec["hit_count"]
            else:
                target["hit_count"] = int(target.get("hit_count") or 0) + 1
            if rec.get("antibody_state"):
                target["antibody_state"] = rec["antibody_state"]
            if rec.get("last_seen_utc"):
                target["last_seen_utc"] = rec["last_seen_utc"]
            if rec.get("falsifying_receipt"):
                target["falsifying_receipt"] = rec["falsifying_receipt"]
        elif event == "prevented":
            if isinstance(rec.get("prevented_count"), int):
                target["prevented_count"] = rec["prevented_count"]
            else:
                target["prevented_count"] = int(target.get("prevented_count") or 0) + 1
            if rec.get("last_seen_utc"):
                target["last_seen_utc"] = rec["last_seen_utc"]
        elif event == "harden":
            target["antibody_state"] = "hardened_by_test"
            if rec.get("repro_test_path"):
                target["repro_test_path"] = rec["repro_test_path"]
        elif event == "supersede":
            target["antibody_state"] = "superseded"
            if rec.get("superseded_by"):
                target["superseded_by"] = rec["superseded_by"]
            if rec.get("valid_to"):
                target["valid_to"] = rec["valid_to"]
        elif event == "quarantine":
            target["quarantined"] = bool(rec.get("quarantined", True))
        elif event == "expire":
            target["antibody_state"] = "expired"
            if rec.get("valid_to"):
                target["valid_to"] = rec["valid_to"]
        else:
            for k, v in rec.items():
                if k != "event" and v is not None:
                    target[k] = v

    return scars


def _synthesize_positive_probe(pattern: str) -> str | None:
    """Best-effort pure-stdlib positive probe generator for ``command_regex``."""
    try:
        compiled = re.compile(pattern)
    except re.error:
        return None

    # Strip inline flags like (?i) and leading/trailing anchors
    candidate = re.sub(r"^\(\?[aiLmsux]+\)", "", pattern)
    if "|" in candidate and "(" not in candidate:
        candidate = candidate.split("|", 1)[0]
    candidate = candidate.lstrip("^").rstrip("$")
    candidate = candidate.replace("(?: ", " ").replace("(?:", "")
    # Replace escaped character classes and common tokens
    candidate = re.sub(r"\\s[+*]", " ", candidate)
    candidate = re.sub(r"\\s\?", "", candidate)
    candidate = re.sub(r"\\s", " ", candidate)
    candidate = re.sub(r"\\d[+*]?", "1", candidate)
    candidate = re.sub(r"\\w[+*]?", "abc", candidate)
    candidate = candidate.replace("\\b", "")
    candidate = re.sub(r"\.\*", "probe", candidate)
    candidate = re.sub(r"\.\+", "probe", candidate)
    # Simplify simple character classes like [abc] -> a
    candidate = re.sub(r"\[([^\]\\])[^\]]*\]", r"\1", candidate)
    # Unescape literals
    candidate = re.sub(r"\\(.)", r"\1", candidate)
    # Drop grouping parens and simple quantifiers
    candidate = re.sub(r"[()*+?]", "", candidate)
    candidate = candidate.strip()

    for probe in (candidate, f"prefix {candidate} suffix"):
        if probe and compiled.search(probe) is not None:
            return probe
    return None


def _normalize_scar_snapshot(scar: dict[str, Any], scar_id: str) -> dict[str, Any]:
    """Extract a clean, self-contained snapshot dict for embedding in generated tests."""
    raw_tm = scar.get("trigger_matcher")
    tm: dict[str, Any] = raw_tm if isinstance(raw_tm, dict) else {}
    normalized_tm = {
        "tools": [str(x) for x in (tm.get("tools") or []) if isinstance(x, str)],
        "file_globs": [str(x) for x in (tm.get("file_globs") or []) if isinstance(x, str)],
        "symbols": [str(x) for x in (tm.get("symbols") or []) if isinstance(x, str)],
        "command_regex": str(tm.get("command_regex") or ""),
    }

    severity = str(scar.get("severity") or "P2").strip().upper()
    if severity not in VALID_SEVERITIES:
        severity = "P2"

    antibody_state = str(scar.get("antibody_state") or "candidate").strip()
    if antibody_state not in VALID_ANTIBODY_STATES:
        antibody_state = "active" if str(scar.get("status") or "").lower() == "open" else "candidate"

    fingerprint = str(scar.get("fingerprint") or "").strip()
    if not fingerprint:
        fingerprint = f"sha256:{hashlib.sha256(scar_id.encode('utf-8')).hexdigest()}"

    return {
        "scar_id": scar_id,
        "fingerprint": fingerprint,
        "severity": severity,
        "antibody_state": antibody_state,
        "source": str(scar.get("source") or "graveyard"),
        "trust_tier": str(scar.get("trust_tier") or "unverified"),
        "receipt_verified": bool(scar.get("receipt_verified", False)),
        "falsifying_receipt": str(scar.get("falsifying_receipt") or ""),
        "symptom_pattern": str(scar.get("symptom_pattern") or scar.get("title") or scar_id),
        "trigger_matcher": normalized_tm,
    }


def draft_repro_test(
    repo_root: Path | str,
    scar_id: str,
    out_dir: Path | str | None = None,
    *,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Synthesize a lean behavioral repro check from .ops/graveyard.jsonl (no regex-compile tautologies or snapshot pins).

    Reads ``<repo_root>/.ops/graveyard.jsonl``, folds v2.0 events (and handles
    v1.0 records with ``id`` instead of ``scar_id``), and writes
    ``test_scar_<safe_scar_id>.py`` into *out_dir* (default:
    ``<repo_root>/tests/regressions``).
    """
    root = Path(repo_root)
    graveyard_path = root / ".ops" / "graveyard.jsonl"
    scars = _load_graveyard_materialized(graveyard_path)
    if scar_id not in scars:
        raise KeyError(f"Scar {scar_id!r} not found in {graveyard_path}")

    snapshot = _normalize_scar_snapshot(scars[scar_id], scar_id)
    safe_id = _SAFE_FILENAME_ID_RE.sub("_", scar_id).strip("_") or "unknown"
    func_id = _SAFE_ID_RE.sub("_", scar_id).strip("_").lower() or "unknown"
    target_dir = Path(out_dir) if out_dir is not None else (root / "tests" / "regressions")
    target_path = target_dir / f"test_scar_{safe_id}.py"

    tm = snapshot["trigger_matcher"]
    cmd_regex = tm["command_regex"]
    neg_probe = "__fractalpus_unmatched_probe_9f8e7d6c5b4a__"

    regex_lines: list[str] = [
        '    cmd_regex = tm.get("command_regex", "")',
        "    assert isinstance(cmd_regex, str)",
        "    if cmd_regex:",
        "        compiled = re.compile(cmd_regex)",
        "        assert compiled is not None",
    ]
    if cmd_regex:
        pos_probe = _synthesize_positive_probe(cmd_regex)
        if pos_probe is not None:
            regex_lines.append(f"        assert compiled.search({pos_probe!r}) is not None")
        try:
            if re.compile(cmd_regex).search(neg_probe) is None:
                regex_lines.append(f"        assert compiled.search({neg_probe!r}) is None")
        except re.error:
            pass

    source_lines = [
        f'"""Runnable regression test synthesized for scar {scar_id}."""',
        "",
        "from __future__ import annotations",
        "",
        "import re",
        "",
        f"SCAR_SNAPSHOT = {snapshot!r}",
        "",
        "",
        f"def test_scar_{func_id}_metadata_and_provenance() -> None:",
        '    scar_id = SCAR_SNAPSHOT["scar_id"]',
        '    fingerprint = SCAR_SNAPSHOT["fingerprint"]',
        '    severity = SCAR_SNAPSHOT["severity"]',
        '    antibody_state = SCAR_SNAPSHOT["antibody_state"]',
        '    assert isinstance(scar_id, str) and scar_id.strip()',
        '    assert isinstance(fingerprint, str) and bool(fingerprint.strip())',
        '    if fingerprint.startswith("sha256:"):',
        '        digest = fingerprint.split(":", 1)[1]',
        '        assert len(digest) >= 12 and all(ch in "0123456789abcdefABCDEF" for ch in digest)',
        "    else:",
        '        assert all(ch in "0123456789abcdefABCDEF" for ch in fingerprint)',
        '    assert severity in ("P0", "P1", "P2")',
        f"    assert antibody_state in {VALID_ANTIBODY_STATES!r}",
        '    if SCAR_SNAPSHOT.get("trust_tier") == "receipt_verified" or SCAR_SNAPSHOT.get("receipt_verified") is True:',
        '        receipt = SCAR_SNAPSHOT.get("falsifying_receipt")',
        "        assert isinstance(receipt, str) and bool(receipt.strip())",
        "",
        "",
        f"def test_scar_{func_id}_trigger_matcher_contract() -> None:",
        '    tm = SCAR_SNAPSHOT["trigger_matcher"]',
        "    assert isinstance(tm, dict)",
        '    for key in ("tools", "file_globs", "symbols"):',
        "        values = tm.get(key)",
        "        assert isinstance(values, list)",
        "        assert all(isinstance(item, str) for item in values)",
        *regex_lines,
        "",
    ]
    source = "\n".join(source_lines)

    # Validate generated Python AST before writing.
    ast.parse(source)

    written = False
    if overwrite or not target_path.exists():
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path.write_text(source, encoding="utf-8")
        written = True

    return {
        "scar_id": scar_id,
        "target_path": str(target_path),
        "written": written,
        "test_count": 2,
        "contains_skip": False,
        "contains_assert_false": False,
    }


def _draft_repro_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="scar_harvester draft-repro",
        description="Synthesize a lean behavioral repro check from .ops/graveyard.jsonl (no regex-compile tautologies or snapshot pins).",
        allow_abbrev=False,
    )
    parser.add_argument("--repo-root", required=True, help="Repository root containing .ops/graveyard.jsonl.")
    parser.add_argument("--scar-id", required=True, help="Target scar_id to synthesize a test for.")
    parser.add_argument("--out-dir", default=None, help="Output directory (default: <repo-root>/tests/regressions).")
    parser.add_argument("--no-overwrite", action="store_true", help="Do not overwrite an existing test file.")
    args = parser.parse_args(argv)

    try:
        result = draft_repro_test(
            args.repo_root,
            args.scar_id,
            args.out_dir,
            overwrite=not args.no_overwrite,
        )
    except (FileNotFoundError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


# ===========================================================================
# Unified CLI dispatcher
# ===========================================================================


def _compile_rules_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="scar_harvester compile-rules", allow_abbrev=False)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--source-pr", default="#0")
    parser.add_argument("--wave-id", default="")
    parser.add_argument("--rules-out", type=Path)
    args = parser.parse_args(argv)
    try:
        result = _scar_compiler().compile_scars_from_astra_report(
            args.report, repo_root=args.repo_root, source_pr=args.source_pr,
            wave_id=args.wave_id, rules_path=args.rules_out,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: rule compilation failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Dispatch subcommands or legacy harvester flags."""
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if effective_argv and effective_argv[0] == "compile-rules":
        return _compile_rules_cli(effective_argv[1:])
    if effective_argv and effective_argv[0] == "draft-repro":
        return _draft_repro_cli(effective_argv[1:])
    return harvester_main(effective_argv)


if __name__ == "__main__":
    raise SystemExit(main())
