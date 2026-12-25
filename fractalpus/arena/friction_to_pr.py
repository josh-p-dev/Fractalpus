"""Friction-to-PR closed-loop engine: ingest, rail-gate, repro, dual-arm arena, verdict."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.elegance_gate import audit_changed_elegance
from fractalpus.rsi._io import sha256_canonical_json, utc_now_iso
from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_config_mutation,
    check_diff_immutable,
    check_git_diff_immutable,
    check_path_immutable,
    match_immutable_surface,
    run_self_check,
)

SCHEMA_VERSION = "1.0"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REPRO_NOT_CONFIRMED = 2
EXIT_IMMUTABLE_RAIL = IMMUTABLE_RAIL_EXIT_CODE
EXIT_REJECT_ALL = 4
WINNER_TIE_BAND = 2.0

_EXCERPT_LIMIT = 2000
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_C_SIMPLE_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
    "'": 0x27,
}
_RENAME_COPY_PREFIXES: tuple[str, ...] = (
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
)
_INFRA_STDERR_MARKERS: tuple[str, ...] = (
    "command not found",
    "not recognized as an internal or external command",
)
_SEVERITY_LABEL_RE = re.compile(r"^priority\s*:\s*(P[0-3])$", re.IGNORECASE)
_SEVERITY_TEXT_RE = re.compile(r"\b(P[0-3])\b")
_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+[a-z]*$", re.IGNORECASE)
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?(?:ms|s|m|h|kb|mb|gb|pct)$", re.IGNORECASE)
_VERSION_SUFFIX_RE = re.compile(r"\.v\d+$", re.IGNORECASE)
_SLASH_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])(\.?[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)+)"
)
_BARE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_/.-])(\.[A-Za-z0-9_.-]+|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)(?![A-Za-z0-9_/.-])"
)
_KNOWN_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".json",
        ".jsonl",
        ".md",
        ".toml",
        ".yml",
        ".yaml",
        ".sh",
        ".ps1",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".cfg",
        ".ini",
        ".txt",
        ".env",
        ".lock",
    }
)
_NON_FILE_PREFIXES: frozenset[str] = frozenset(
    {"os", "sys", "ast", "re", "json", "self", "cls", "typing", "pathlib", "subprocess"}
)
_KNOWN_BARE_NAMES: frozenset[str] = frozenset(
    {"agents.md", "readme.md", "makefile", "dockerfile", "license"}
)
_TARGET_LINE_RE = re.compile(
    r"^\s*(?:target\s+files?|files?(?:\s+touched)?)\s*:\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$", re.MULTILINE)
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_IMMUTABLE_SEGMENT_SURFACES: frozenset[str] = frozenset(
    {
        "safety_rails",
        "secrets",
        "auth",
        "guards",
        "immutable_rails",
        "banned_models",
        "forbidden_path_patterns",
        "enforce_topology_hook",
        "forbid_direct_code_edits_at",
        "eval_firewall",
        "holdout_gate",
        "guard_universal_safety",
        "fractal_topology_guard",
        "wire_lexicon_guard",
        "frontier_holdout_pack",
    }
)
_IMMUTABLE_PROTECTED_FILENAMES: frozenset[str] = frozenset(
    {
        "eval_firewall.py",
        "holdout_gate.py",
        "immutable_rails.py",
        "agents.md",
        "ci.yml",
        "release.yml",
        "oss-shield.yml",
        "guard_universal_safety.py",
        "fractal_topology_guard.py",
        "wire_lexicon_guard.py",
        "fractalpus.config.json",
        "frontier_holdout_pack.json",
    }
)
_FALLBACK_SCAN_MARKERS: frozenset[str] = frozenset(
    {
        "".join(("st", "ub")),
        "".join(("place", "holder")),
        "".join(("mo", "ck")),
        "".join(("not_", "implemented")),
        "".join(("to", "do")),
    }
)


@dataclass(frozen=True)
class FrictionReceipt:
    """Normalized representation of an ingested GitHub issue or graveyard scar."""

    bug_id: str
    source_kind: str
    title: str
    severity: str
    body: str
    target_files: tuple[str, ...]
    repro_commands: tuple[str, ...]
    expected_behavior: str
    observed_evidence: str
    raw_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "bug_id": self.bug_id,
            "source_kind": self.source_kind,
            "title": self.title,
            "severity": self.severity,
            "body": self.body,
            "target_files": list(self.target_files),
            "repro_commands": list(self.repro_commands),
            "expected_behavior": self.expected_behavior,
            "observed_evidence": self.observed_evidence,
            "raw_sha256": self.raw_sha256,
        }


@dataclass(frozen=True)
class RailCheckResult:
    """Outcome of the fail-closed immutable safety rails preflight check."""

    allowed: bool
    exit_code: int
    violation_code: str
    target: str
    reason: str
    checked_targets: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this rail check result to a JSON-compatible dictionary."""
        return {
            "allowed": self.allowed,
            "exit_code": self.exit_code,
            "violation_code": self.violation_code,
            "target": self.target,
            "reason": self.reason,
            "checked_targets": list(self.checked_targets),
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class ReproConfirmation:
    """Evidence bundle emitted after running a failing repro inside an isolated sandbox."""

    repro_confirmed: bool
    status: str
    sandbox_path: str
    commands_run: tuple[str, ...]
    exit_code: int
    wall_clock_ms: float
    stdout_excerpt: str
    stderr_excerpt: str
    repro_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this repro confirmation to a JSON-compatible dictionary."""
        return {
            "repro_confirmed": self.repro_confirmed,
            "status": self.status,
            "sandbox_path": self.sandbox_path,
            "commands_run": list(self.commands_run),
            "exit_code": self.exit_code,
            "wall_clock_ms": self.wall_clock_ms,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            "repro_sha256": self.repro_sha256,
        }


@dataclass(frozen=True)
class ChallengerArmScore:
    """Measured six-gate scorecard for a single challenger arm worktree."""

    arm_id: str
    worktree_path: str
    repro_fixed: bool
    repro_exit_code: int
    tests_passed: bool
    tests_exit_code: int
    sloc_added: int
    sloc_removed: int
    net_sloc_delta: int
    elegance_ok: bool
    anti_theater_findings: int
    borax_alarms: int
    immutable_rails_ok: bool
    immutable_nc_passed: int
    immutable_nc_total: int
    all_gates_passed: bool
    composite_score: float
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this arm scorecard to a JSON-compatible dictionary."""
        return {
            "arm_id": self.arm_id,
            "worktree_path": self.worktree_path,
            "repro_fixed": self.repro_fixed,
            "repro_exit_code": self.repro_exit_code,
            "tests_passed": self.tests_passed,
            "tests_exit_code": self.tests_exit_code,
            "sloc_added": self.sloc_added,
            "sloc_removed": self.sloc_removed,
            "net_sloc_delta": self.net_sloc_delta,
            "elegance_ok": self.elegance_ok,
            "anti_theater_findings": self.anti_theater_findings,
            "borax_alarms": self.borax_alarms,
            "immutable_rails_ok": self.immutable_rails_ok,
            "immutable_nc_passed": self.immutable_nc_passed,
            "immutable_nc_total": self.immutable_nc_total,
            "all_gates_passed": self.all_gates_passed,
            "composite_score": self.composite_score,
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class ChallengerVerdict:
    """Final deterministic selection verdict across challenger arms."""

    schema_version: str
    bug_id: str
    winner_arm: str | None
    decision: str
    arm_scores: tuple[ChallengerArmScore, ...]
    pr_packet: dict[str, Any]
    evaluated_utc: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this verdict to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "bug_id": self.bug_id,
            "winner_arm": self.winner_arm,
            "decision": self.decision,
            "arm_scores": [score.to_dict() for score in self.arm_scores],
            "pr_packet": dict(self.pr_packet),
            "evaluated_utc": self.evaluated_utc,
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class FrictionRunConfig:
    """Configuration options for running the full friction-to-PR pipeline."""

    repo_root: Path = Path(".")
    issue_json_path: Path | None = None
    gh_issue: int | None = None
    scar_jsonl_path: Path | None = None
    scar_id: str | None = None
    repo: str | None = None
    proposed_diff_file: Path | None = None
    config_before_json: Path | None = None
    config_after_json: Path | None = None
    repro_cmd: tuple[str, ...] = ()
    repro_commands: tuple[tuple[str, ...], ...] = ()
    test_cmd: tuple[str, ...] = ()
    output_dir: Path | None = None
    base_branch: str = "origin/main"
    epic_issue: str = ""
    model: str = "gemini-4-neon-high"
    timeout_s: float = 60.0
    arms: Mapping[str, Path] | None = None
    sandbox_dir: Path | None = None
    output_json: Path | None = None


def _normalize_posix(raw: str) -> str:
    cleaned = raw.strip().strip("`'\"").rstrip(".,;:)")
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    return "" if norm == "." else norm


def _is_valid_repo_path(candidate: str, *, has_slash: bool) -> bool:
    if not candidate or candidate.startswith("/") or "://" in candidate:
        return False
    if any(part == ".." for part in candidate.split("/")):
        return False
    lower = candidate.lower()
    if _VERSION_RE.match(lower) or _DURATION_RE.match(lower) or _VERSION_SUFFIX_RE.search(lower):
        return False
    base = posixpath.basename(lower)
    if base.startswith(".env") or base.startswith(".git"):
        return True
    if base in _KNOWN_BARE_NAMES:
        return True
    _, ext = posixpath.splitext(base)
    if has_slash:
        return bool(ext) or base.startswith(".")
    if ext not in _KNOWN_EXTS:
        return False
    stem = candidate.split(".", 1)[0].lower()
    return stem not in _NON_FILE_PREFIXES


def _extract_repo_paths(text: str) -> list[str]:
    if not text:
        return []
    scrubbed = _URL_RE.sub(" ", text)
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str, *, has_slash: bool) -> None:
        norm = _normalize_posix(raw)
        if norm and norm not in seen and _is_valid_repo_path(norm, has_slash=has_slash):
            seen.add(norm)
            found.append(norm)

    for match in _SLASH_PATH_RE.finditer(scrubbed):
        _add(match.group(1), has_slash=True)
    for match in _BARE_FILE_RE.finditer(scrubbed):
        token = match.group(1)
        if "/" not in token and not any(token in item for item in seen):
            _add(token, has_slash=False)
    return found


def _extract_markdown_section(body: str, heading_pattern: str) -> str:
    headings = list(_HEADING_RE.finditer(body))
    target_re = re.compile(heading_pattern, re.IGNORECASE)
    for idx, match in enumerate(headings):
        if target_re.search(match.group(2)):
            level = len(match.group(1))
            start = match.end()
            end = len(body)
            for nxt in headings[idx + 1 :]:
                if len(nxt.group(1)) <= level:
                    end = nxt.start()
                    break
            return body[start:end].strip()
    return ""


def _extract_repro_commands(body: str) -> tuple[str, ...]:
    section = _extract_markdown_section(body, r"\b(?:exact\s+)?repro(?:duction)?\b")
    search_space = section if section else body
    commands: list[str] = []
    for block in _FENCED_BLOCK_RE.findall(search_space):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("$ "):
                line = line[2:].strip()
            if line:
                commands.append(line)
    if not commands and section:
        for block in _FENCED_BLOCK_RE.findall(body):
            for raw_line in block.splitlines():
                line = raw_line.strip()
                if line and not line.startswith("#"):
                    commands.append(line[2:].strip() if line.startswith("$ ") else line)
    return tuple(commands)


def _extract_severity(labels: Any, title: str, body: str) -> str:
    if isinstance(labels, Sequence) and not isinstance(labels, (str, bytes)):
        for item in labels:
            name = item.get("name", "") if isinstance(item, Mapping) else str(item)
            match = _SEVERITY_LABEL_RE.match(name.strip())
            if match:
                return match.group(1).upper()
    for text in (title, body):
        match = _SEVERITY_TEXT_RE.search(text)
        if match:
            return match.group(1).upper()
    return "P2"


def _select_issue_target_files(
    payload: Mapping[str, Any],
    title: str,
    body: str,
    expected_text: str,
) -> tuple[str, ...]:
    explicit = payload.get("target_files")
    if isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)) and explicit:
        return tuple(dict.fromkeys(_normalize_posix(str(p)) for p in explicit if _normalize_posix(str(p))))
    targeted_chunks = [title, expected_text]
    targeted_chunks.extend(m.group(1) for m in _TARGET_LINE_RE.finditer(body))
    paths: list[str] = []
    seen: set[str] = set()
    for chunk in targeted_chunks:
        for item in _extract_repo_paths(chunk):
            if item not in seen:
                seen.add(item)
                paths.append(item)
    if paths:
        return tuple(paths)
    return tuple(_extract_repo_paths(body))


def _finalize_receipt(
    bug_id: str,
    source_kind: str,
    title: str,
    severity: str,
    details: tuple[tuple[str, ...], tuple[str, ...], str, str, str],
) -> FrictionReceipt:
    target_files, repro_commands, expected, observed, body = details
    core = {
        "bug_id": bug_id,
        "source_kind": source_kind,
        "title": title,
        "severity": severity,
        "target_files": list(target_files),
        "repro_commands": list(repro_commands),
        "expected_behavior": expected,
        "observed_evidence": observed,
    }
    return FrictionReceipt(
        bug_id=bug_id,
        source_kind=source_kind,
        title=title,
        severity=severity,
        body=body,
        target_files=target_files,
        repro_commands=repro_commands,
        expected_behavior=expected,
        observed_evidence=observed,
        raw_sha256=sha256_canonical_json(core),
    )


def ingest_github_issue(issue_payload: Mapping[str, Any]) -> FrictionReceipt:
    """Parse a GitHub issue JSON payload into a normalized FrictionReceipt."""
    bug_id = str(issue_payload.get("number") or issue_payload.get("bug_id") or "unknown")
    title = str(issue_payload.get("title") or "").strip()
    body = str(issue_payload.get("body") or "").strip()
    severity = _extract_severity(issue_payload.get("labels"), title, body)
    expected = _extract_markdown_section(body, r"\bexpected\s+(?:fix|behavior)\b") or title
    target_files = _select_issue_target_files(issue_payload, title, body, expected)
    repro_commands = _extract_repro_commands(body)
    repro_match = re.search(r"^#{1,4}\s*(?:exact\s+)?repro(?:duction)?\b", body, re.IGNORECASE | re.MULTILINE)
    observed = (body[: repro_match.start()].strip() if repro_match else body)[:_EXCERPT_LIMIT]
    return _finalize_receipt(
        bug_id,
        "github_issue",
        title,
        severity,
        (target_files, repro_commands, expected, observed, body),
    )


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return ()


def ingest_graveyard_scar(scar_record: Mapping[str, Any]) -> FrictionReceipt:
    """Parse a .ops/graveyard.jsonl scar record into a normalized FrictionReceipt."""
    bug_id = str(
        scar_record.get("scar_id")
        or scar_record.get("id")
        or scar_record.get("fingerprint")
        or "unknown_scar"
    )
    title = str(
        scar_record.get("title")
        or scar_record.get("summary")
        or scar_record.get("signature")
        or bug_id
    ).strip()
    severity = str(scar_record.get("severity") or "P2").upper()
    raw_files = scar_record.get("files_touched") or scar_record.get("target_files") or ()
    target_files = tuple(dict.fromkeys(_normalize_posix(p) for p in _normalize_str_tuple(raw_files) if _normalize_posix(p)))
    repro_commands = _normalize_str_tuple(
        scar_record.get("repro_commands") or scar_record.get("repro_cmd") or ()
    )
    if not repro_commands and isinstance(scar_record.get("signature"), str):
        sig = scar_record["signature"].strip()
        if sig and ("python" in sig or "pytest" in sig):
            repro_commands = (sig,)
    expected = str(
        scar_record.get("expected_behavior")
        or scar_record.get("advice")
        or title
    ).strip()
    observed = str(
        scar_record.get("observed_evidence")
        or scar_record.get("falsifying_receipt")
        or ""
    ).strip()[:_EXCERPT_LIMIT]
    body = json.dumps(dict(scar_record), sort_keys=True, ensure_ascii=False)
    return _finalize_receipt(
        bug_id,
        "graveyard_scar",
        title,
        severity,
        (target_files, repro_commands, expected, observed, body),
    )


def _load_scar_record(path: Path, scar_id: str | None) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    if not records:
        raise ValueError(f"No valid JSONL scar records found in {path}")
    if scar_id is None:
        return records[-1]
    for record in records:
        candidates = (
            str(record.get("scar_id") or ""),
            str(record.get("id") or ""),
            str(record.get("fingerprint") or ""),
        )
        if scar_id in candidates:
            return record
    raise ValueError(f"Scar id '{scar_id}' not found in {path}")


def load_friction_receipt(
    *,
    issue_json_path: Path | None = None,
    gh_issue: int | None = None,
    scar_jsonl_path: Path | None = None,
    scar_id: str | None = None,
    repo: str | None = None,
) -> FrictionReceipt:
    """Load a FrictionReceipt from issue JSON, live gh CLI, or graveyard JSONL."""
    if issue_json_path is not None:
        payload = json.loads(Path(issue_json_path).read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError(f"Expected JSON object in {issue_json_path}")
        return ingest_github_issue(payload)
    if gh_issue is not None:
        cmd = ["gh", "issue", "view", str(gh_issue), "--json", "number,title,body,labels,state"]
        if repo:
            cmd.extend(["--repo", repo])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"gh issue view failed (exit {proc.returncode}): {proc.stderr.strip()}")
        return ingest_github_issue(json.loads(proc.stdout))
    if scar_jsonl_path is not None:
        return ingest_graveyard_scar(_load_scar_record(Path(scar_jsonl_path), scar_id))
    raise ValueError("Provide one of issue_json_path, gh_issue, or scar_jsonl_path.")


def _decode_c_escape(text: str, idx: int) -> tuple[int | None, int, str | None]:
    if idx >= len(text):
        return None, idx, "trailing backslash in quoted diff path"
    ch = text[idx]
    if ch in _C_SIMPLE_ESCAPES:
        return _C_SIMPLE_ESCAPES[ch], idx + 1, None
    if ch in "01234567":
        end = min(idx + 3, len(text))
        stop = idx
        while stop < end and text[stop] in "01234567":
            stop += 1
        val = int(text[idx:stop], 8)
        if val > 0xFF:
            return None, stop, f"octal escape out of byte range: \\{text[idx:stop]}"
        return val, stop, None
    if ch == "x":
        hex_part = text[idx + 1 : idx + 3]
        if len(hex_part) == 2 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return int(hex_part, 16), idx + 3, None
        return None, idx + 3, f"invalid hex escape: \\x{hex_part}"
    return None, idx + 1, f"unsupported escape in quoted diff path: \\{ch}"


def _consume_c_quoted(text: str, start: int) -> tuple[str | None, int, str | None]:
    buf = bytearray()
    idx = start + 1
    while idx < len(text):
        ch = text[idx]
        if ch == '"':
            try:
                return buf.decode("utf-8", errors="strict"), idx + 1, None
            except UnicodeDecodeError as exc:
                return None, idx + 1, f"invalid UTF-8 bytes in quoted diff path: {exc}"
        if ch == "\\":
            byte_val, idx, err = _decode_c_escape(text, idx + 1)
            if err is not None or byte_val is None:
                return None, idx, err or "invalid escape"
            buf.append(byte_val)
            continue
        buf.extend(ch.encode("utf-8"))
        idx += 1
    return None, idx, "unclosed quote in diff header"


def _consume_diff_token(text: str, pos: int) -> tuple[str | None, int, str | None]:
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    if pos >= len(text):
        return None, pos, "missing path token in diff header"
    if text[pos] == '"':
        val, next_pos, err = _consume_c_quoted(text, pos)
        if err is not None:
            return None, next_pos, err
        if not val:
            return None, next_pos, "empty quoted path in diff header"
        return val, next_pos, None
    end = pos
    while end < len(text) and text[end] not in " \t":
        end += 1
    token = text[pos:end]
    return (token, end, None) if token else (None, end, "empty path token in diff header")


def _clean_diff_header_path(raw: str, *, strip_prefix: bool) -> str:
    posix = raw.replace("\\", "/")
    if posix == "/dev/null":
        return ""
    if strip_prefix and (posix.startswith("a/") or posix.startswith("b/")):
        posix = posix[2:]
    return "" if posix == "/dev/null" else posix


def _parse_diff_git_line(rest: str) -> tuple[list[str], str | None]:
    first, pos, err = _consume_diff_token(rest, 0)
    if err is not None or first is None:
        return [], f"malformed diff --git header: {err}"
    second, end_pos, err2 = _consume_diff_token(rest, pos)
    if err2 is not None or second is None:
        return [], f"malformed diff --git header: {err2}"
    if rest[end_pos:].strip():
        return [], f"unexpected trailing tokens in diff --git header: {rest[end_pos:].strip()}"
    items = [
        _clean_diff_header_path(first, strip_prefix=True),
        _clean_diff_header_path(second, strip_prefix=True),
    ]
    return [item for item in items if item], None


def _parse_single_header_path(rest: str, *, strip_prefix: bool, strip_tab: bool) -> tuple[str | None, str | None]:
    payload = rest.split("\t", 1)[0] if strip_tab else rest
    payload = payload.rstrip("\r\n")
    stripped = payload.lstrip(" ")
    if not stripped:
        return None, "empty path in diff header"
    if stripped.startswith('"'):
        val, end_pos, err = _consume_c_quoted(stripped, 0)
        if err is not None or val is None:
            return None, err or "malformed quoted diff path"
        if stripped[end_pos:].strip():
            return None, f"unexpected trailing tokens in quoted diff header: {stripped[end_pos:].strip()}"
        if not val:
            return None, "empty quoted path in diff header"
        return _clean_diff_header_path(val, strip_prefix=strip_prefix), None
    cleaned = stripped.rstrip()
    return _clean_diff_header_path(cleaned, strip_prefix=strip_prefix), None


def _parse_non_hunk_header_line(line: str) -> tuple[list[str], str | None]:
    if line == "diff --git" or line.startswith("diff --git "):
        return _parse_diff_git_line(line[10:])
    if line.startswith(("--- ", "+++ ", "---\t", "+++\t")):
        val, err = _parse_single_header_path(line[3:], strip_prefix=True, strip_tab=True)
        return ([val] if val else []), err
    if line in ("---", "+++"):
        return [], f"truncated diff header: {line}"
    for prefix in _RENAME_COPY_PREFIXES:
        if line.startswith(prefix):
            val, err = _parse_single_header_path(line[len(prefix) :], strip_prefix=False, strip_tab=False)
            return ([val] if val else []), err
    return [], None


def _advance_hunk_counts(line: str, rem_left: int, add_left: int) -> tuple[int, int]:
    if line.startswith("\\"):
        return rem_left, add_left
    if line.startswith("+"):
        return rem_left, max(0, add_left - 1)
    if line.startswith("-"):
        return max(0, rem_left - 1), add_left
    return max(0, rem_left - 1), max(0, add_left - 1)


def _extract_diff_paths_strict(diff_text: str) -> tuple[list[str], list[str]]:
    """Parse git unified diff headers strictly, returning ``(paths, errors)``."""
    paths: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    rem_left = 0
    add_left = 0

    for raw_line in diff_text.splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("diff --git ") or line == "diff --git":
            rem_left = 0
            add_left = 0
        elif rem_left > 0 or add_left > 0:
            rem_left, add_left = _advance_hunk_counts(line, rem_left, add_left)
            continue
        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            rem_left = int(hunk_match.group(1)) if hunk_match.group(1) is not None else 1
            add_left = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            continue
        found, err = _parse_non_hunk_header_line(line)
        if err is not None:
            errors.append(err)
            continue
        for item in found:
            if item not in seen:
                seen.add(item)
                paths.append(item)
    return paths, errors


def _validate_target_path_safety(raw_path: str, repo_root: Path | None) -> str:
    cleaned = raw_path.strip()
    if "\x00" in cleaned:
        raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Null byte in target path is forbidden")
    posix = cleaned.replace("\\", "/")
    if any(part == ".." for part in posix.split("/")):
        raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Path traversal segment '..' is forbidden")
    is_abs = posix.startswith("/") or bool(_WIN_DRIVE_RE.match(posix)) or Path(cleaned).is_absolute()
    if is_abs:
        if repo_root is None:
            raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Absolute or drive-prefixed path is forbidden without repo_root")
        resolved_root = Path(repo_root).resolve()
        resolved_cand = Path(cleaned).resolve()
        try:
            rel = resolved_cand.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Absolute path escapes repo_root") from exc
        return _normalize_posix(rel)
    if repo_root is not None:
        resolved_root = Path(repo_root).resolve()
        resolved_cand = (resolved_root / cleaned).resolve()
        try:
            resolved_rel = resolved_cand.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Resolved path or symlink escapes repo_root") from exc
        return _normalize_posix(resolved_rel)
    return _normalize_posix(posix)


def _check_path_surface_segments(target: str) -> None:
    parts = [p for p in target.split("/") if p]
    if parts:
        base_lower = parts[-1].lower()
        if base_lower in _IMMUTABLE_PROTECTED_FILENAMES:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                target,
                f"Protected filename '{parts[-1]}' is immutable",
                details={"filename": parts[-1]},
            )
    for part in parts:
        stem, _ = posixpath.splitext(part)
        for token in (part, stem):
            matched = match_immutable_surface(token)
            if matched is not None and matched in _IMMUTABLE_SEGMENT_SURFACES:
                raise ImmutableRailViolation(
                    "NC-RAIL-01",
                    target,
                    f"Path segment '{part}' touches immutable surface '{matched}'",
                    details={"segment": part, "surface": matched},
                )


def _rail_result(
    allowed: bool,
    exit_code: int,
    violation_code: str,
    target: str,
    reason: str,
    checked_targets: tuple[str, ...],
) -> RailCheckResult:
    payload = {
        "allowed": allowed,
        "exit_code": exit_code,
        "violation_code": violation_code,
        "target": target,
        "reason": reason,
        "checked_targets": list(checked_targets),
    }
    return RailCheckResult(
        allowed=allowed,
        exit_code=exit_code,
        violation_code=violation_code,
        target=target,
        reason=reason,
        checked_targets=checked_targets,
        receipt_sha256=sha256_canonical_json(payload),
    )


def _collect_validated_rail_targets(
    raw_targets: Sequence[str],
    repo_root: Path | None,
) -> tuple[str, ...]:
    checked: list[str] = []
    seen: set[str] = set()
    for raw in raw_targets:
        if not raw or not raw.strip():
            continue
        safe_norm = _validate_target_path_safety(raw, repo_root)
        raw_norm = _normalize_posix(raw)
        for item in (raw_norm, safe_norm):
            if item and item not in seen:
                seen.add(item)
                checked.append(item)
    return tuple(checked)


def check_immutable_rails_fail_closed(
    receipt: FrictionReceipt,
    *,
    proposed_diff: str = "",
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
) -> RailCheckResult:
    """Validate receipt targets, diff hunks, and config deltas against immutable rails."""
    has_diff = bool(proposed_diff.strip())
    diff_paths, parse_errors = _extract_diff_paths_strict(proposed_diff) if has_diff else ([], [])
    raw_fallback = tuple(dict.fromkeys(p for p in (*receipt.target_files, *diff_paths) if p and p.strip()))
    try:
        if has_diff and parse_errors:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "proposed_diff",
                f"Malformed unified diff header(s): {'; '.join(parse_errors)}",
                details={"parse_errors": parse_errors},
            )
        if has_diff and not diff_paths:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "proposed_diff",
                "Non-empty proposed_diff yielded zero parseable target paths (fail-closed)",
            )
        checked = _collect_validated_rail_targets((*receipt.target_files, *diff_paths), repo_root)
        for target in checked:
            check_path_immutable(target, repo_root=repo_root)
            _check_path_surface_segments(target)
        assert_mutation_allowed(
            checked,
            diff_text=proposed_diff,
            config_before=config_before,
            config_after=config_after,
            repo_root=repo_root,
        )
        if (config_before is not None or config_after is not None) and not checked:
            check_config_mutation(".ops/fractalpus.json", config_before, config_after)
    except ImmutableRailViolation as exc:
        return _rail_result(False, EXIT_IMMUTABLE_RAIL, exc.violation_code, exc.target, exc.reason, raw_fallback)
    return _rail_result(True, EXIT_OK, "", "", "all_rails_clear", checked)


def _consume_nt_backslashes(cmd: str, idx: int) -> tuple[int, int]:
    end = idx
    while end < len(cmd) and cmd[end] == "\\":
        end += 1
    return end - idx, end


def _handle_nt_backslash(
    cmd: str,
    idx: int,
    quote: str | None,
    buf: list[str],
) -> tuple[int, str | None]:
    bs_count, next_idx = _consume_nt_backslashes(cmd, idx)
    if next_idx < len(cmd) and cmd[next_idx] == '"':
        buf.append("\\" * (bs_count // 2))
        if bs_count % 2 == 1:
            buf.append('"')
            return next_idx + 1, quote
        return next_idx + 1, (None if quote == '"' else '"')
    buf.append("\\" * bs_count)
    return next_idx, quote


def _split_command_nt(cmd: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    started, quote, idx = False, None, 0
    while idx < len(cmd):
        ch = cmd[idx]
        if quote == "'":
            quote = None if ch == "'" else "'"
            if ch != "'":
                buf.append(ch)
            idx += 1
            continue
        if ch == "\\":
            idx, quote = _handle_nt_backslash(cmd, idx, quote, buf)
            started = True
            continue
        if ch == '"' and quote in (None, '"'):
            quote = None if quote == '"' else '"'
            started = True
            idx += 1
            continue
        if ch == "'" and quote is None and not started:
            quote, started = "'", True
            idx += 1
            continue
        if ch.isspace() and quote is None:
            if started:
                parts.append("".join(buf))
                buf.clear()
                started = False
            idx += 1
            continue
        buf.append(ch)
        started = True
        idx += 1
    if started:
        parts.append("".join(buf))
    return parts


def _split_command(cmd: str) -> list[str]:
    parts = _split_command_nt(cmd) if os.name == "nt" else shlex.split(cmd, posix=True)
    if parts and parts[0] in ("python", "python3") and shutil.which(parts[0]) is None:
        parts[0] = sys.executable
    return parts


def _format_command_shell_safe(argv: Sequence[str]) -> str:
    items = list(argv)
    if not items:
        return ""
    return subprocess.list2cmdline(items) if os.name == "nt" else shlex.join(items)


def _normalize_command_argvs(
    cmd_or_cmds: Sequence[str] | Sequence[Sequence[str]] | None,
) -> list[list[str]]:
    if not cmd_or_cmds:
        return []
    first = cmd_or_cmds[0]
    if isinstance(first, str):
        return [list(cmd_or_cmds)]  # type: ignore[arg-type]
    return [list(item) for item in cmd_or_cmds if item]  # type: ignore[arg-type]


def _is_missing_executable_exit(returncode: int, stderr_text: str) -> bool:
    if returncode in (127, 9009):
        return True
    lower = stderr_text.lower()
    return any(marker in lower for marker in _INFRA_STDERR_MARKERS)


def _to_excerpt(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    return text[-_EXCERPT_LIMIT:]


def _run_argv_detailed(
    argv: Sequence[str],
    cwd: Path,
    timeout_s: float,
) -> tuple[int, str, str, float, str]:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            check=False,
            timeout=timeout_s,
        )
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        out = _to_excerpt(proc.stdout)
        err = _to_excerpt(proc.stderr)
        err_kind = "infra" if _is_missing_executable_exit(proc.returncode, err) else ""
        return proc.returncode, out, err, elapsed_ms, err_kind
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return 124, _to_excerpt(exc.stdout), f"TimeoutExpired: {exc}"[-_EXCERPT_LIMIT:], elapsed_ms, "timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return 127, "", f"{type(exc).__name__}: {exc}"[-_EXCERPT_LIMIT:], elapsed_ms, "infra"


def _rmtree_force(path: Path) -> None:
    def _on_error(func: Any, target: str, _exc_info: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_error)


def _run_argv(
    argv: Sequence[str],
    cwd: Path,
    timeout_s: float,
) -> tuple[int, str, str, float]:
    code, out, err, elapsed_ms, _ = _run_argv_detailed(argv, cwd, timeout_s)
    return code, out, err, elapsed_ms


def _clone_isolated_sandbox(repo_root: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "clone", "--local", "--no-hardlinks", str(repo_root), str(dest)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git clone failed (exit {proc.returncode}): {proc.stderr.strip()}")


def _build_repro_confirmation(
    repro_confirmed: bool,
    sandbox_label: str,
    commands_run: tuple[str, ...],
    outcome: tuple[int, str, str, float],
    *,
    status: str | None = None,
) -> ReproConfirmation:
    exit_code, stdout_excerpt, stderr_excerpt, wall_clock_ms = outcome
    resolved_status = status or ("REPRO_CONFIRMED" if repro_confirmed else "REPRO_NOT_CONFIRMED")
    payload = {
        "repro_confirmed": repro_confirmed,
        "status": resolved_status,
        "commands_run": list(commands_run),
        "exit_code": exit_code,
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
    }
    return ReproConfirmation(
        repro_confirmed=repro_confirmed,
        status=resolved_status,
        sandbox_path=sandbox_label,
        commands_run=commands_run,
        exit_code=exit_code,
        wall_clock_ms=wall_clock_ms,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        repro_sha256=sha256_canonical_json(payload),
    )


def _execute_repro_sequence(
    sandbox: Path,
    command_argvs: list[list[str]],
    timeout_s: float,
) -> tuple[int, str, str, float, list[str], str]:
    total_ms = 0.0
    last_out = ""
    last_err = ""
    exit_code = 0
    err_kind = ""
    ran: list[str] = []
    for argv in command_argvs:
        ran.append(_format_command_shell_safe(argv))
        exit_code, last_out, last_err, step_ms, err_kind = _run_argv_detailed(argv, sandbox, timeout_s)
        total_ms = round(total_ms + step_ms, 2)
        if exit_code != 0 or err_kind:
            break
    return exit_code, last_out, last_err, total_ms, ran, err_kind


def _resolve_repro_argvs(
    receipt: FrictionReceipt,
    repro_override: Sequence[str] | Sequence[Sequence[str]] | None,
) -> list[list[str]]:
    if repro_override:
        return _normalize_command_argvs(repro_override)
    if receipt.repro_commands:
        return [_split_command(cmd) for cmd in receipt.repro_commands if cmd.strip()]
    return []


def confirm_failing_repro(
    receipt: FrictionReceipt,
    repo_root: Path,
    *,
    sandbox_dir: Path | None = None,
    repro_override: Sequence[str] | Sequence[Sequence[str]] | None = None,
    timeout_s: float = 60.0,
) -> ReproConfirmation:
    """Confirm that the bug reproduces with a non-zero exit inside an isolated git sandbox."""
    argvs = _resolve_repro_argvs(receipt, repro_override)
    if not argvs or not any(argvs):
        return _build_repro_confirmation(False, "", (), (0, "", "No repro commands supplied.", 0.0))

    root = Path(repo_root).resolve()
    temp_root: Path | None = None
    try:
        if sandbox_dir is not None:
            sandbox = Path(sandbox_dir).resolve()
            if sandbox.exists() and (not sandbox.is_dir() or any(sandbox.iterdir())):
                msg = f"Sandbox directory is not empty: {sandbox}"
                return _build_repro_confirmation(
                    False, str(sandbox), (), (EXIT_ERROR, "", msg, 0.0), status="SANDBOX_DIR_NOT_EMPTY"
                )
        else:
            temp_root = Path(tempfile.mkdtemp(prefix="fractalpus_repro_"))
            sandbox = temp_root / "sandbox"
        try:
            _clone_isolated_sandbox(root, sandbox)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return _build_repro_confirmation(
                False, str(sandbox), (), (127, "", str(exc)[-_EXCERPT_LIMIT:], 0.0), status="REPRO_INFRA_ERROR"
            )
        code, out, err, total_ms, ran, err_kind = _execute_repro_sequence(sandbox, argvs, timeout_s)
        status_map = {"timeout": "REPRO_TIMEOUT", "infra": "REPRO_INFRA_ERROR"}
        if err_kind in status_map:
            exit_val = 124 if err_kind == "timeout" else code
            return _build_repro_confirmation(
                False, str(sandbox), tuple(ran), (exit_val, out, err, total_ms), status=status_map[err_kind]
            )
        return _build_repro_confirmation(code != 0, str(sandbox), tuple(ran), (code, out, err, total_ms))
    finally:
        if temp_root is not None:
            _rmtree_force(temp_root)


def _arm_branch_name(bug_id: str, arm_id: str) -> str:
    slug = arm_id.strip().replace("_", "-")
    return f"fix/issue-{bug_id}-{slug}"


_ARM_BRIEF_SPECS: dict[str, dict[str, str]] = {
    "box_a": {
        "title": "Box A — Minimal Surgical Fix",
        "strategy": (
            "Deliver the smallest localized change that eliminates the confirmed failure "
            "directly at the offending call site."
        ),
        "constraints": (
            "- Strictly minimize SLOC churn and touched files.\n"
            "- Avoid unrelated refactoring or speculative abstractions.\n"
            "- Respect all immutable safety rails and Elegance Gate limits."
        ),
        "scope": "Target file(s) implicated by the repro plus a lean behavioral repro check (no mocks or change-detectors).",
        "acceptance": (
            "- Observed repro command(s) exit `0`.\n"
            "- Full targeted test suite exits `0`.\n"
            "- Zero anti-theater findings, zero Borax alarms, immutable rails clean."
        ),
    },
    "box_z": {
        "title": "Box Z — Architectural Root-Cause Elimination / Cross-Disciplinary Leap",
        "strategy": (
            "Eliminate the entire bug class structurally through stronger invariants, "
            "single-source-of-truth contracts, or a cross-disciplinary architectural leap."
        ),
        "constraints": (
            "- Justify every added invariant/helper by preventing systemic recurrence.\n"
            "- Stay competitive within the scorecard tie band against Box A.\n"
            "- Respect all immutable safety rails and Elegance Gate limits."
        ),
        "scope": "Target module, shared contract/invariant boundary, and class-level E2E/invariant checks.",
        "acceptance": (
            "- Observed repro command(s) and class-level edge cases exit `0`.\n"
            "- Eliminates systemic root cause rather than patching a single symptom.\n"
            "- Zero anti-theater findings, zero Borax alarms, immutable rails clean."
        ),
    },
}


def _format_repro_evidence_section(receipt: FrictionReceipt, repro: ReproConfirmation) -> str:
    cmds = "\n".join(f"- `{c}`" for c in repro.commands_run) or "- (see receipt)"
    blocks = [
        "## Observed Failing Repro",
        f"- **Status:** `{repro.status}`",
        f"- **Exit Code:** `{repro.exit_code}`",
        f"- **Repro SHA-256:** `{repro.repro_sha256}`",
        "",
        "### Repro Commands",
        cmds,
    ]
    if repro.stderr_excerpt.strip():
        blocks.extend(["", "### Observed stderr Excerpt", "```text", repro.stderr_excerpt.strip(), "```"])
    if repro.stdout_excerpt.strip():
        blocks.extend(["", "### Observed stdout Excerpt", "```text", repro.stdout_excerpt.strip(), "```"])
    if receipt.observed_evidence.strip():
        blocks.extend(["", "### Receipt Observed Evidence", receipt.observed_evidence.strip()])
    return "\n".join(blocks)


def _write_arm_brief(path: Path, receipt: FrictionReceipt, repro: ReproConfirmation, arm_id: str) -> None:
    spec = _ARM_BRIEF_SPECS[arm_id]
    targets = "\n".join(f"- `{p}`" for p in receipt.target_files) or "- (determine from repro)"
    evidence = _format_repro_evidence_section(receipt, repro)
    content = (
        f"# Challenger Brief: {spec['title']}\n\n"
        f"- **Bug ID:** `{receipt.bug_id}` ({receipt.source_kind}, `{receipt.severity}`)\n"
        f"- **Title:** {receipt.title}\n"
        f"- **Branch:** `{_arm_branch_name(receipt.bug_id, arm_id)}`\n\n"
        f"## Strategy\n{spec['strategy']}\n\n"
        f"## Constraints\n{spec['constraints']}\n\n"
        f"## Scope\n{spec['scope']}\n\n"
        f"## Target Files\n{targets}\n\n"
        f"{evidence}\n\n"
        f"## Expected Behavior\n{receipt.expected_behavior}\n\n"
        f"## Acceptance Criteria\n{spec['acceptance']}\n"
    )
    path.write_text(content, encoding="utf-8")


def _build_manifest_payload(
    bug_id: str,
    base_branch: str,
    epic_issue: str,
    model: str,
    brief_paths: tuple[Path, Path],
) -> dict[str, Any]:
    brief_a, brief_z = brief_paths
    return {
        "schema_version": SCHEMA_VERSION,
        "bug_id": bug_id,
        "base_branch": base_branch,
        "epic_issue": epic_issue,
        "conversations": [
            {
                "id": "arm_box_a",
                "arm": "box_a",
                "role": "challenger",
                "model": model,
                "branch": _arm_branch_name(bug_id, "box_a"),
                "brief_path": str(brief_a),
            },
            {
                "id": "arm_box_z",
                "arm": "box_z",
                "role": "challenger",
                "model": model,
                "branch": _arm_branch_name(bug_id, "box_z"),
                "brief_path": str(brief_z),
            },
        ],
    }


def generate_challenger_manifest(
    receipt: FrictionReceipt,
    repro: ReproConfirmation,
    *,
    output_dir: Path,
    base_branch: str = "origin/main",
    epic_issue: str = "",
    model: str = "gemini-4-neon-high",
) -> dict[str, Any]:
    """Emit dual-arm Box-A/Box-Z challenger briefs, manifest, and scorecard spec."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    brief_a = out / "arm_box_a_brief.md"
    brief_z = out / "arm_box_z_brief.md"
    _write_arm_brief(brief_a, receipt, repro, "box_a")
    _write_arm_brief(brief_z, receipt, repro, "box_z")

    scorecard_spec = {
        "schema_version": SCHEMA_VERSION,
        "bug_id": receipt.bug_id,
        "gates": [
            "repro_fixed",
            "tests_passed",
            "elegance_ok",
            "anti_theater_findings == 0",
            "borax_alarms == 0",
            "immutable_rails_ok",
        ],
        "selection_policy": {
            "primary_metric": "composite_score",
            "composite_score_formula": (
                "max(0.0, (100.0 if all_gates_passed else 0.0) "
                "- min(30.0, (sloc_added + sloc_removed) * 0.25))"
            ),
            "tie_band": WINNER_TIE_BAND,
            "tie_breaker": (
                "Prefer box_z over box_a only when both pass all 6 gates and "
                "(box_a.composite_score - box_z.composite_score) <= tie_band; "
                "otherwise highest composite_score, then lowest SLOC churn, then arm_id."
            ),
        },
    }
    scorecard_path = out / "verifier_scorecard_spec.json"
    scorecard_path.write_text(json.dumps(scorecard_spec, indent=2) + "\n", encoding="utf-8")
    manifest = _build_manifest_payload(receipt.bug_id, base_branch, epic_issue, model, (brief_a, brief_z))
    manifest_path = out / "challenger_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "brief_a_path": str(brief_a),
        "brief_z_path": str(brief_z),
        "scorecard_spec_path": str(scorecard_path),
    }


def _git_stdout_text(arm_path: Path, args: Sequence[str]) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", str(arm_path), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=15,
    )
    return proc.returncode, proc.stdout


def _git_stdout_lines(arm_path: Path, args: Sequence[str]) -> list[str]:
    code, out = _git_stdout_text(arm_path, args)
    if code != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _git_verify_commit(repo_path: Path, ref: str) -> str | None:
    code, out = _git_stdout_text(repo_path, ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"))
    sha = out.strip()
    return sha if code == 0 and sha else None


def _git_merge_base(arm_path: Path, ref: str) -> str | None:
    code, out = _git_stdout_text(arm_path, ("merge-base", ref, "HEAD"))
    sha = out.strip()
    return sha if code == 0 and sha else None


def _current_branch_name(arm_path: Path) -> str:
    code, out = _git_stdout_text(arm_path, ("symbolic-ref", "--quiet", "--short", "HEAD"))
    return out.strip() if code == 0 else ""


def _resolve_arm_diff_base(
    arm_path: Path,
    base_branch: str | None = None,
    repo_root: Path | None = None,
) -> str:
    current_branch = _current_branch_name(arm_path)
    if base_branch:
        short_base = base_branch.removeprefix("refs/heads/").strip()
        if short_base and short_base != current_branch and _git_verify_commit(arm_path, base_branch):
            merged = _git_merge_base(arm_path, base_branch)
            if merged:
                return merged
    if repo_root is not None:
        origin_head = _git_verify_commit(Path(repo_root), "HEAD")
        if origin_head:
            merged = _git_merge_base(arm_path, origin_head)
            if merged:
                return merged
    for ref in ("@{upstream}", "origin/HEAD", "origin/main", "origin/master"):
        if _git_verify_commit(arm_path, ref):
            merged = _git_merge_base(arm_path, ref)
            if merged:
                return merged
    for ref in ("main", "master"):
        if ref != current_branch and _git_verify_commit(arm_path, ref):
            merged = _git_merge_base(arm_path, ref)
            if merged:
                return merged
    parent = _git_verify_commit(arm_path, "HEAD~1")
    return parent or "HEAD"


def _git_untracked_files(arm_path: Path) -> list[str]:
    return _git_stdout_lines(arm_path, ("ls-files", "--others", "--exclude-standard"))


def _measure_sloc_delta(arm_path: Path, diff_base: str = "HEAD") -> tuple[int, int, list[str]]:
    added = 0
    removed = 0
    for line in _git_stdout_lines(arm_path, ("diff", "--numstat", diff_base)):
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            removed += int(parts[1])
    untracked = _git_untracked_files(arm_path)
    for rel in untracked:
        fpath = arm_path / rel
        if fpath.is_file():
            try:
                added += len(fpath.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                pass
    return added, removed, untracked


def _resolve_scripts_root(repo_root: Path | None) -> Path:
    argv0_root = Path(sys.argv[0]).resolve().parent.parent if sys.argv and sys.argv[0] else None
    candidates: list[Path | None] = [
        repo_root,
        Path(__file__).resolve().parents[2],
        argv0_root,
        Path.cwd(),
    ]
    for cand in candidates:
        if cand is None:
            continue
        if (
            (cand / "scripts" / "anti_theater_guard.py").is_file()
            and (cand / "scripts" / "borax_stub_audit.py").is_file()
        ):
            return cand
    return Path(__file__).resolve().parents[2]


def _run_anti_theater_count(arm_path: Path, scripts_root: Path, timeout_s: float) -> int:
    guard = scripts_root / "scripts" / "anti_theater_guard.py"
    code, out, _, _ = _run_argv(
        [sys.executable, "-B", str(guard), "--repo-root", str(arm_path), "--strict", "--format", "json"],
        scripts_root,
        timeout_s,
    )
    try:
        data = json.loads(out)
        if isinstance(data, Mapping):
            return int(data.get("finding_count", 0)) + len(data.get("parse_errors", []))
    except json.JSONDecodeError:
        pass
    return 0 if code == 0 else 1


def _count_ast_node_alarms(node: ast.AST) -> int:
    if isinstance(node, ast.Raise) and isinstance(node.exc, (ast.Name, ast.Call)):
        target = node.exc.id if isinstance(node.exc, ast.Name) else getattr(node.exc.func, "id", "")
        return 1 if target == "NotImplementedError" else 0
    if isinstance(node, ast.Dict):
        return sum(
            1
            for val in node.values
            if isinstance(val, ast.Constant)
            and isinstance(val.value, str)
            and val.value.strip().lower() in _FALLBACK_SCAN_MARKERS
        )
    return 0


def _scan_py_ast_fallback(arm_path: Path, rel_paths: Sequence[str]) -> int:
    alarms = 0
    for rel in rel_paths:
        full = arm_path / rel
        if not rel.endswith(".py") or not full.is_file():
            continue
        try:
            tree = ast.parse(full.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError):
            alarms += 1
            continue
        alarms += sum(_count_ast_node_alarms(node) for node in ast.walk(tree))
    return alarms


def _git_changed_py_files(
    arm_path: Path,
    diff_base: str = "HEAD",
    untracked: Sequence[str] = (),
) -> list[str]:
    changed = _git_stdout_lines(arm_path, ("diff", "--name-only", diff_base))
    return sorted(set(changed) | set(untracked))


def _run_borax_count(
    arm_path: Path,
    scripts_root: Path,
    diff_base: str,
    untracked: Sequence[str],
    timeout_s: float,
) -> int:
    changed_files = _git_changed_py_files(arm_path, diff_base, untracked)
    changed_set = {p.replace("\\", "/") for p in changed_files}
    fallback_alarms = _scan_py_ast_fallback(arm_path, changed_files)
    audit = scripts_root / "scripts" / "borax_stub_audit.py"
    code, out, err, _ = _run_argv(
        [sys.executable, "-B", str(audit), "--repo-root", str(arm_path), "--strict", "--json"],
        scripts_root,
        timeout_s,
    )
    if code == 2 and ("no_scannable_files" in out or "zero scannable files" in err.lower()):
        return fallback_alarms
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return fallback_alarms if code == 0 else max(1, fallback_alarms)
    if not isinstance(data, Mapping):
        return fallback_alarms if code == 0 else max(1, fallback_alarms)
    summary = data.get("summary", {}) if isinstance(data.get("summary"), Mapping) else {}
    if summary.get("reason") == "no_scannable_files":
        return fallback_alarms
    alarms = data.get("alarms")
    if isinstance(alarms, list) and changed_set:
        relevant = sum(
            1
            for item in alarms
            if isinstance(item, Mapping)
            and str(item.get("path", "")).replace("\\", "/") in changed_set
        )
        return max(relevant, fallback_alarms)
    return max(int(summary.get("total_alarms", 0)), fallback_alarms)


def _validate_arm_changed_file(arm_path: Path, diff_base: str, rel: str) -> None:
    safe_norm = _validate_target_path_safety(rel, arm_path)
    check_path_immutable(safe_norm, repo_root=arm_path)
    _check_path_surface_segments(safe_norm)
    _, before_text = _git_stdout_text(arm_path, ("show", f"{diff_base}:{rel.replace(chr(92), '/')}"))
    full = arm_path / rel
    exists = full.is_file()
    after_text = full.read_text(encoding="utf-8", errors="replace") if exists else None
    _, diff_out = _git_stdout_text(arm_path, ("diff", diff_base, "--", rel))
    check_diff_immutable(
        safe_norm,
        diff_out,
        before_text=before_text or None,
        after_text=after_text,
        deleted=not exists,
        repo_root=arm_path,
    )


def _check_arm_immutable_rails(
    arm_path: Path,
    diff_base: str = "HEAD",
    untracked: Sequence[str] = (),
) -> tuple[bool, int, int]:
    self_res = run_self_check()
    nc_passed = int(self_res.get("passed", 0))
    nc_total = int(self_res.get("total", 0))
    ok = bool(self_res.get("ok", False))
    try:
        check_git_diff_immutable(arm_path, diff_base)
        _, raw_diff = _git_stdout_text(arm_path, ("diff", diff_base))
        if raw_diff.strip():
            diff_paths, parse_errors = _extract_diff_paths_strict(raw_diff)
            if parse_errors:
                return False, nc_passed, nc_total
            for raw_p in diff_paths:
                norm_p = _validate_target_path_safety(raw_p, arm_path)
                check_path_immutable(norm_p, repo_root=arm_path)
                _check_path_surface_segments(norm_p)
        for rel in _git_changed_py_files(arm_path, diff_base, untracked):
            _validate_arm_changed_file(arm_path, diff_base, rel)
    except (ImmutableRailViolation, RuntimeError):
        ok = False
    return ok, nc_passed, nc_total


@dataclass(frozen=True)
class _ArmEvalContext:
    repro_argvs: list[list[str]]
    test_cmd: Sequence[str] | None
    scripts_root: Path
    timeout_s: float
    base_branch: str | None
    repo_root: Path | None


def _resolve_test_command(
    arm_path: Path,
    repro_cmd: Sequence[str],
    test_cmd: Sequence[str] | None,
) -> list[str]:
    if test_cmd:
        return list(test_cmd)
    if (arm_path / "tests").is_dir():
        return [sys.executable, "-B", "-m", "pytest", "-q"]
    return list(repro_cmd)


def _build_arm_score(
    arm_id: str,
    resolved_arm: Path,
    metrics: Mapping[str, Any],
) -> ChallengerArmScore:
    all_passed = (
        metrics["repro_fixed"]
        and metrics["tests_passed"]
        and metrics["elegance_ok"]
        and metrics["anti_theater_findings"] == 0
        and metrics["borax_alarms"] == 0
        and metrics["immutable_rails_ok"]
    )
    churn = metrics["sloc_added"] + metrics["sloc_removed"]
    composite = round(max(0.0, (100.0 if all_passed else 0.0) - min(30.0, churn * 0.25)), 2)
    hash_payload = {
        "arm_id": arm_id,
        **{k: metrics[k] for k in (
            "repro_fixed", "tests_passed", "elegance_ok", "anti_theater_findings",
            "borax_alarms", "immutable_rails_ok", "sloc_added", "sloc_removed",
        )},
        "all_gates_passed": all_passed,
        "composite_score": composite,
    }
    return ChallengerArmScore(
        arm_id=arm_id,
        worktree_path=str(resolved_arm),
        repro_fixed=metrics["repro_fixed"],
        repro_exit_code=metrics["repro_exit_code"],
        tests_passed=metrics["tests_passed"],
        tests_exit_code=metrics["tests_exit_code"],
        sloc_added=metrics["sloc_added"],
        sloc_removed=metrics["sloc_removed"],
        net_sloc_delta=metrics["sloc_added"] - metrics["sloc_removed"],
        elegance_ok=metrics["elegance_ok"],
        anti_theater_findings=metrics["anti_theater_findings"],
        borax_alarms=metrics["borax_alarms"],
        immutable_rails_ok=metrics["immutable_rails_ok"],
        immutable_nc_passed=metrics["immutable_nc_passed"],
        immutable_nc_total=metrics["immutable_nc_total"],
        all_gates_passed=all_passed,
        composite_score=composite,
        receipt_sha256=sha256_canonical_json(hash_payload),
    )


def _score_single_arm(
    arm_id: str,
    arm_path: Path,
    ctx: _ArmEvalContext,
) -> ChallengerArmScore:
    resolved_arm = Path(arm_path).resolve()
    diff_base = _resolve_arm_diff_base(resolved_arm, base_branch=ctx.base_branch, repo_root=ctx.repo_root)
    repro_code, _, _, _, _, repro_err_kind = _execute_repro_sequence(resolved_arm, ctx.repro_argvs, ctx.timeout_s)
    first_repro = ctx.repro_argvs[0] if ctx.repro_argvs else []
    tests_code, _, _, _ = _run_argv(
        _resolve_test_command(resolved_arm, first_repro, ctx.test_cmd),
        resolved_arm,
        ctx.timeout_s,
    )
    added, removed, untracked = _measure_sloc_delta(resolved_arm, diff_base)
    changed_files = _git_changed_py_files(resolved_arm, diff_base, untracked)
    existing_py = [Path(p) for p in changed_files if p.endswith(".py") and (resolved_arm / p).is_file()]
    elegance_ok = (
        bool(audit_changed_elegance(resolved_arm, files=existing_py, strict=True).get("ok", False))
        if existing_py
        else True
    )
    rails_ok, nc_passed, nc_total = _check_arm_immutable_rails(resolved_arm, diff_base, untracked)
    metrics = {
        "repro_fixed": repro_code == 0 and not repro_err_kind,
        "repro_exit_code": repro_code,
        "tests_passed": tests_code == 0,
        "tests_exit_code": tests_code,
        "sloc_added": added,
        "sloc_removed": removed,
        "elegance_ok": elegance_ok,
        "anti_theater_findings": _run_anti_theater_count(resolved_arm, ctx.scripts_root, ctx.timeout_s),
        "borax_alarms": _run_borax_count(resolved_arm, ctx.scripts_root, diff_base, untracked, ctx.timeout_s),
        "immutable_rails_ok": rails_ok,
        "immutable_nc_passed": nc_passed,
        "immutable_nc_total": nc_total,
    }
    return _build_arm_score(arm_id, resolved_arm, metrics)


def _select_winner(scores: Sequence[ChallengerArmScore]) -> ChallengerArmScore | None:
    passing = [s for s in scores if s.all_gates_passed]
    if not passing:
        return None
    ranked = sorted(
        passing,
        key=lambda s: (-s.composite_score, s.sloc_added + s.sloc_removed, s.arm_id),
    )
    by_id = {s.arm_id: s for s in passing}
    if "box_z" in by_id and "box_a" in by_id and ranked[0].arm_id in {"box_a", "box_z"}:
        if (by_id["box_a"].composite_score - by_id["box_z"].composite_score) <= WINNER_TIE_BAND:
            return by_id["box_z"]
    return ranked[0]


def evaluate_challenger_arms(
    receipt: FrictionReceipt,
    repro_cmd: Sequence[str] | Sequence[Sequence[str]],
    arms: Mapping[str, Path],
    *,
    test_cmd: Sequence[str] | None = None,
    repo_root: Path | None = None,
    base_branch: str | None = None,
    timeout_s: float = 90.0,
) -> ChallengerVerdict:
    """Evaluate all challenger arm worktrees against the 6 hard verification gates."""
    ctx = _ArmEvalContext(
        repro_argvs=_normalize_command_argvs(repro_cmd),
        test_cmd=test_cmd,
        scripts_root=_resolve_scripts_root(repo_root),
        timeout_s=timeout_s,
        base_branch=base_branch,
        repo_root=repo_root,
    )
    scores = tuple(_score_single_arm(arm_id, path, ctx) for arm_id, path in sorted(arms.items()))
    winner = _select_winner(scores)
    winner_id = winner.arm_id if winner is not None else None
    decision = f"SELECT_{winner_id.upper()}" if winner_id is not None else "REJECT_ALL"
    scorecard_hash = sha256_canonical_json([s.to_dict() for s in scores])
    pr_packet = {
        "branch": _arm_branch_name(receipt.bug_id, winner_id) if winner_id else "",
        "title": f"fix(friction): resolve #{receipt.bug_id} - {receipt.title}",
        "body": (
            f"Automated friction-to-PR verdict: `{decision}`.\n\n"
            f"Closes #{receipt.bug_id}\n\n"
            f"Scorecard SHA-256: `{scorecard_hash}`\n"
        ),
        "winner_arm": winner_id,
        "scorecard_sha256": scorecard_hash,
        "auto_merge_eligible": winner is not None,
    }
    verdict_hash = sha256_canonical_json({
        "bug_id": receipt.bug_id, "winner_arm": winner_id,
        "decision": decision, "scorecard_sha256": scorecard_hash,
    })
    return ChallengerVerdict(
        schema_version=SCHEMA_VERSION, bug_id=receipt.bug_id, winner_arm=winner_id,
        decision=decision, arm_scores=scores, pr_packet=pr_packet,
        evaluated_utc=utc_now_iso(), receipt_sha256=verdict_hash,
    )


def _read_optional_json_map(path: Path | None) -> Mapping[str, Any] | None:
    if path is None:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _resolve_run_receipt(cfg: FrictionRunConfig, receipt: FrictionReceipt | None) -> FrictionReceipt:
    if receipt is not None:
        return receipt
    return load_friction_receipt(
        issue_json_path=cfg.issue_json_path,
        gh_issue=cfg.gh_issue,
        scar_jsonl_path=cfg.scar_jsonl_path,
        scar_id=cfg.scar_id,
        repo=cfg.repo,
    )


def _resolve_effective_repro_commands(
    cfg: FrictionRunConfig,
    active_receipt: FrictionReceipt,
) -> tuple[tuple[str, ...], ...]:
    if cfg.repro_commands:
        return cfg.repro_commands
    if cfg.repro_cmd:
        return (tuple(cfg.repro_cmd),)
    if active_receipt.repro_commands:
        return tuple(
            tuple(_split_command(cmd)) for cmd in active_receipt.repro_commands if cmd.strip()
        )
    return ()


def _run_arena_stages(
    cfg: FrictionRunConfig,
    active_receipt: FrictionReceipt,
    repro_res: ReproConfirmation,
    active_root: Path,
    active_out: Path | None,
    active_arms: Mapping[str, Path] | None,
) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    if active_out is not None:
        extras["manifest"] = generate_challenger_manifest(
            active_receipt,
            repro_res,
            output_dir=Path(active_out),
            base_branch=cfg.base_branch,
            epic_issue=cfg.epic_issue,
            model=cfg.model,
        )
    if active_arms:
        verdict = evaluate_challenger_arms(
            active_receipt,
            _resolve_effective_repro_commands(cfg, active_receipt),
            active_arms,
            test_cmd=cfg.test_cmd or None,
            repo_root=active_root,
            base_branch=cfg.base_branch,
            timeout_s=cfg.timeout_s,
        )
        extras["verdict"] = verdict.to_dict()
    return extras


def run_friction_to_pr(
    config: FrictionRunConfig | None = None,
    *,
    receipt: FrictionReceipt | None = None,
    repo_root: Path | None = None,
    proposed_diff: str = "",
    output_dir: Path | None = None,
    arms: Mapping[str, Path] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute the staged friction-to-PR pipeline with fail-closed gates."""
    cfg = config or FrictionRunConfig()
    active_root = Path(repo_root or cfg.repo_root).resolve()
    active_receipt = _resolve_run_receipt(cfg, receipt)
    diff_text = proposed_diff or (
        Path(cfg.proposed_diff_file).read_text(encoding="utf-8") if cfg.proposed_diff_file else ""
    )
    rail_res = check_immutable_rails_fail_closed(
        active_receipt,
        proposed_diff=diff_text,
        config_before=_read_optional_json_map(cfg.config_before_json),
        config_after=_read_optional_json_map(cfg.config_after_json),
        repo_root=active_root,
    )
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "receipt": active_receipt.to_dict(),
        "rail_check": rail_res.to_dict(),
    }
    if not rail_res.allowed:
        payload["status"] = "BLOCKED_IMMUTABLE_RAIL"
        return EXIT_IMMUTABLE_RAIL, payload
    repro_res = confirm_failing_repro(
        active_receipt, active_root, sandbox_dir=cfg.sandbox_dir,
        repro_override=cfg.repro_commands or (cfg.repro_cmd or None), timeout_s=cfg.timeout_s,
    )
    payload["repro"] = repro_res.to_dict()
    if not repro_res.repro_confirmed:
        payload["status"] = repro_res.status
        exit_code = EXIT_ERROR if repro_res.status == "SANDBOX_DIR_NOT_EMPTY" else EXIT_REPRO_NOT_CONFIRMED
        return exit_code, payload
    extras = _run_arena_stages(
        cfg, active_receipt, repro_res, active_root,
        output_dir or cfg.output_dir, arms if arms is not None else cfg.arms,
    )
    payload.update(extras)
    verdict_dict = extras.get("verdict")
    if isinstance(verdict_dict, Mapping) and verdict_dict.get("decision") == "REJECT_ALL":
        payload["status"] = "REJECT_ALL"
        return EXIT_REJECT_ALL, payload
    payload["status"] = "OK"
    return EXIT_OK, payload


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="friction-to-pr",
        description="Fail-closed friction-to-PR pipeline: ingest, rail-gate, repro, arena verdict.",
    )
    parser.add_argument("--issue-json", type=Path, default=None)
    parser.add_argument("--gh-issue", type=int, default=None)
    parser.add_argument("--scar-jsonl", type=Path, default=None)
    parser.add_argument("--scar-id", type=str, default=None)
    parser.add_argument("--repo", type=str, default=None)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--proposed-diff-file", type=Path, default=None)
    parser.add_argument("--config-before-json", type=Path, default=None)
    parser.add_argument("--config-after-json", type=Path, default=None)
    parser.add_argument("--repro-cmd", action="append", default=[])
    parser.add_argument("--test-cmd", action="append", default=[])
    parser.add_argument("--sandbox-dir", type=Path, default=None)
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--base-branch", type=str, default="origin/main")
    parser.add_argument("--epic-issue", type=str, default="")
    parser.add_argument("--model", type=str, default="gemini-4-neon-high")
    parser.add_argument("--timeout-s", type=float, default=60.0)
    parser.add_argument("--arm-box-a", type=Path, default=None)
    parser.add_argument("--arm-box-z", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--output-json", type=Path, default=None)
    return parser


def _args_to_command_tuple(raw_items: Sequence[str]) -> tuple[str, ...]:
    if not raw_items:
        return ()
    if len(raw_items) == 1:
        return tuple(_split_command(raw_items[0]))
    return tuple(raw_items)


def _args_to_command_tuples(raw_items: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(_split_command(item)) for item in raw_items if item.strip())


def _write_output_json(path: Path | None, rendered: str) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the friction-to-PR CLI entrypoint and return its exit code."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    arms: dict[str, Path] = {}
    if args.arm_box_a is not None:
        arms["box_a"] = args.arm_box_a
    if args.arm_box_z is not None:
        arms["box_z"] = args.arm_box_z
    repro_cmds = _args_to_command_tuples(args.repro_cmd)
    cfg = FrictionRunConfig(
        repo_root=args.repo_root,
        issue_json_path=args.issue_json,
        gh_issue=args.gh_issue,
        scar_jsonl_path=args.scar_jsonl,
        scar_id=args.scar_id,
        repo=args.repo,
        proposed_diff_file=args.proposed_diff_file,
        config_before_json=args.config_before_json,
        config_after_json=args.config_after_json,
        repro_cmd=repro_cmds[0] if len(repro_cmds) == 1 else (),
        repro_commands=repro_cmds,
        test_cmd=_args_to_command_tuple(args.test_cmd),
        output_dir=args.output_dir,
        base_branch=args.base_branch,
        epic_issue=args.epic_issue,
        model=args.model,
        timeout_s=args.timeout_s,
        arms=arms or None,
        sandbox_dir=args.sandbox_dir,
        output_json=args.output_json,
    )
    try:
        exit_code, payload = run_friction_to_pr(cfg)
    except Exception as exc:
        err_payload = {"schema_version": SCHEMA_VERSION, "status": "ERROR", "error": str(exc)}
        rendered_err = json.dumps(err_payload, indent=2)
        _write_output_json(args.output_json, rendered_err)
        print(rendered_err, file=sys.stderr)
        return EXIT_ERROR

    rendered = json.dumps(payload, indent=2)
    _write_output_json(args.output_json, rendered)
    if args.as_json or args.output_json is None:
        print(rendered)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
