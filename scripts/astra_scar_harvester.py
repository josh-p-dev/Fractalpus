#!/usr/bin/env python3
"""Harvest Astra Pass-1 markdown receipts into a structured scar eval pack.

Pure-stdlib CLI and library that parses numbered-list findings, markdown table
rows, and heading-based findings under severity sections while skipping
``NOT ASSESSED`` receipts cleanly.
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
from typing import Any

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
    r"\*\*\d+\.\s*(?:\[[^\]]+\]\s*)?(?:\[(P[0-2])\]|(P[0-2]))\s*[—\-–:]?\s*(.+?)\*\*)",
)
_PLAIN_NUMBERED_RE = re.compile(r"^\s*\d+\.\s+\*\*(.+?)\*\*\s*(.*)$")
_HEADING_SEVERITY_RE = re.compile(r"^#{2,3}\s+.*?\b(P[0-2])\b.*$", re.IGNORECASE)
_SUBHEADING_FINDING_RE = re.compile(r"^###\s+(?:\d+\.\s*)?(.+?)\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")
_FIX_LINE_RE = re.compile(r"^\s*\*\*Fix:\*\*\s*(.+)$", re.IGNORECASE)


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


_SECRET_KV_RE = re.compile(
    r"""\b(token|api[_-]?key|secret|password)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
    re.IGNORECASE,
)
_ABS_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\/\s`'\"]+|/(?:home|Users)/[^/\s`'\"]+)(?:[/\\][^\s`'\"]*)?",
    re.IGNORECASE,
)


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


def _detect_verdict(text: str) -> str:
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
    clean_paths = []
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


def parse_receipt_file(path: Path) -> list[dict[str, Any]]:
    """Parse a single Astra Pass-1 markdown receipt file into scar records."""
    path = Path(path)
    text = path.read_text(encoding="utf-8", errors="replace")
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

        # Section heading tracking (e.g. "## P0 findings", "## P1 findings", "## Additional P2 finding")
        if stripped.startswith("## ") and not stripped.startswith("### "):
            m_sev = _HEADING_SEVERITY_RE.match(stripped)
            current_sev = m_sev.group(1).upper() if m_sev else None
            i += 1
            continue

        # Style 1: Numbered finding with explicit severity, e.g.:
        # "1. **P0 — Title.** [EXECUTED]" or "**2. [SOURCE TRACE ONLY] P1 — Title.**"
        m_num = _NUMBERED_FINDING_RE.match(line)
        if m_num:
            sev = (m_num.group(1) or m_num.group(2) or m_num.group(4) or m_num.group(5)).upper()
            title = m_num.group(3) or m_num.group(6)
            block_lines: list[str] = []
            inline_rest = line[m_num.end():].strip()
            if inline_rest:
                block_lines.append(inline_rest)
            fix_lines: list[str] = []
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    # Stop on blank line if next non-empty line starts a new finding/heading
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
            paths = _extract_paths(block)
            ce = block if block else title
            exp = " ".join(fix_lines) if fix_lines else _default_expected(title)
            records.append(_make_record(source_pr, verdict, sev, title, ce, exp, paths))
            continue

        # Style 1b: Plain numbered finding under a severity heading (e.g. "### P0 findings")
        if stripped.startswith("### "):
            m_hsev = _HEADING_SEVERITY_RE.match(stripped)
            if m_hsev:
                current_sev = m_hsev.group(1).upper()
                i += 1
                continue
            # Style 3: Subheading finding under a severity heading (e.g. "### 1. Title" under "## P1 findings")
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

        # Style 2: Markdown table row like "| P0 | `path:line` | Finding |"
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
                records.append(
                    _make_record(source_pr, verdict, sev, title, finding_cell, _default_expected(title), paths)
                )
                i += 1
                continue

        # Style 3b: Inline P2/P1/P0 paragraph under "## Additional P2 finding"
        if current_sev in VALID_SEVERITIES and stripped and not stripped.startswith(("|", "-", "*", ">", "`")):
            if _extract_paths(stripped) and not stripped.lower().startswith("note:"):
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
    """Merge incoming records into existing records, keeping existing status on id collisions."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for rec in existing:
        rid = rec["id"]
        if rid not in merged:
            order.append(rid)
        merged[rid] = dict(rec)
    for rec in incoming:
        rid = rec["id"]
        if rid in merged:
            preserved_status = merged[rid].get("status", rec.get("status", "open"))
            updated = dict(rec)
            updated["status"] = preserved_status
            merged[rid] = updated
        else:
            order.append(rid)
            merged[rid] = dict(rec)
    return [merged[rid] for rid in order]


def harvest_dirs(input_dirs: list[Path], min_severity: str = "P2") -> list[dict[str, Any]]:
    """Parse all markdown receipt files in ``input_dirs`` and filter by ``min_severity``."""
    threshold = SEVERITY_RANK.get(min_severity.upper(), 2)
    collected: list[dict[str, Any]] = []
    for d in input_dirs:
        p = Path(d)
        if p.is_file() and p.suffix.lower() == ".md":
            collected.extend(parse_receipt_file(p))
            continue
        if not p.is_dir():
            continue
        for md_file in sorted(p.glob("*.md")):
            if "astra" not in md_file.name.lower():
                continue
            collected.extend(parse_receipt_file(md_file))
    filtered = [r for r in collected if SEVERITY_RANK.get(r["severity"], 99) <= threshold]
    return dedupe_records(filtered)


def build_draft_actions_plan(records: list[dict[str, Any]], *, dry_run: bool = True) -> dict[str, Any]:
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
            f"Regression stub for scar {scar_id} ({severity}, {source_pr}).",
            "",
            f"Title: {title_text}",
            f"Counterexample: {counterexample}",
            f"Expected behavior: {expected_behavior}",
            f"Affected paths: {paths_display}",
        ]
        doc_text = "\n".join(doc_lines)
        skip_reason = f"TODO: implement regression for scar {scar_id}"
        pytest_stub = (
            "import pytest\n"
            "\n"
            "\n"
            f"@pytest.mark.skip(reason={skip_reason!r})\n"
            f"def test_scar_{scar_id}():\n"
            f"    {doc_text!r}\n"
            f"    assert False, {skip_reason!r}\n"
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
            "pytest_stub": pytest_stub,
            "gh_ticket_draft": {
                "title": ticket_title,
                "body": ticket_body,
                "labels": labels,
                "board_cmd": board_cmd,
            },
        })

    return {
        "schema_version": DRAFT_ACTIONS_SCHEMA_VERSION,
        "dry_run": bool(dry_run),
        "actions": actions,
    }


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
            try:
                ast.parse(pytest_stub)
            except SyntaxError as exc:
                errors.append(f"{prefix}.pytest_stub is not valid Python: {exc.msg}")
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Harvest Astra Pass-1 receipts into a scar eval pack.",
        allow_abbrev=False,
    )
    parser.add_argument("--input-dir", action="append", default=[], help="Directory containing Astra markdown receipts (repeatable).")
    parser.add_argument("--out", required=True, help="Output file path (.json or .jsonl).")
    parser.add_argument("--format", dest="fmt", choices=("json", "jsonl"), default="json", help="Output format.")
    parser.add_argument("--min-severity", choices=("P0", "P1", "P2"), default="P2", help="Minimum severity to include.")
    parser.add_argument("--merge-existing", action="store_true", help="Merge with existing output file.")
    parser.add_argument("--strict", action="store_true", help="Exit 2 on zero records or schema errors.")
    parser.add_argument("--draft-actions-out", help="Optional output path for draft actions plan JSON.")
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply draft actions instead of dry-run (requires --draft-actions-out).",
    )
    args = parser.parse_args(argv)

    input_dirs = [Path(d) for d in args.input_dir]
    incoming = harvest_dirs(input_dirs, min_severity=args.min_severity)
    out_path = Path(args.out)

    if args.merge_existing and out_path.exists():
        existing = _load_existing(out_path, args.fmt)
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

    if args.draft_actions_out:
        plan = build_draft_actions_plan(records, dry_run=not args.apply)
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


if __name__ == "__main__":
    raise SystemExit(main())
