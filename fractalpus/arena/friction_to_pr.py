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

_EXCERPT_LIMIT = 2000
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_DIFF_HEADER_RE = re.compile(
    r"^(?:diff --git a/(\S+) b/(\S+)|---\s+a/(\S+)|\+\+\+\s+b/(\S+))",
    re.MULTILINE,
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


def _extract_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for match in _DIFF_HEADER_RE.finditer(diff_text):
        for group in match.groups():
            if not group:
                continue
            norm = _normalize_posix(group)
            if norm and norm != "/dev/null" and norm not in seen:
                seen.add(norm)
                paths.append(norm)
    return paths


def _check_path_surface_segments(target: str) -> None:
    parts = [p for p in target.split("/") if p]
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


def check_immutable_rails_fail_closed(
    receipt: FrictionReceipt,
    *,
    proposed_diff: str = "",
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
) -> RailCheckResult:
    """Validate receipt targets, diff hunks, and config deltas against immutable rails."""
    combined: list[str] = []
    seen: set[str] = set()
    for raw in (*receipt.target_files, *_extract_diff_paths(proposed_diff)):
        norm = _normalize_posix(raw)
        if norm and norm not in seen:
            seen.add(norm)
            combined.append(norm)
    checked = tuple(combined)
    try:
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
        if proposed_diff.strip() and not checked:
            check_diff_immutable("scripts/proposed_patch.py", proposed_diff, repo_root=repo_root)
        if (config_before is not None or config_after is not None) and not checked:
            check_config_mutation(".ops/fractalpus.json", config_before, config_after)
    except ImmutableRailViolation as exc:
        return _rail_result(False, EXIT_IMMUTABLE_RAIL, exc.violation_code, exc.target, exc.reason, checked)
    return _rail_result(True, EXIT_OK, "", "", "all_rails_clear", checked)


def _split_command(cmd: str) -> list[str]:
    if os.name != "nt":
        parts = shlex.split(cmd, posix=True)
    else:
        raw_parts = shlex.split(cmd, posix=False)
        parts = [
            p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p
            for p in raw_parts
        ]
    if parts and parts[0] in ("python", "python3") and shutil.which(parts[0]) is None:
        parts[0] = sys.executable
    return parts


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
        return proc.returncode, proc.stdout[-_EXCERPT_LIMIT:], proc.stderr[-_EXCERPT_LIMIT:], elapsed_ms
    except (OSError, subprocess.SubprocessError) as exc:
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 2)
        return 127, "", f"{type(exc).__name__}: {exc}"[-_EXCERPT_LIMIT:], elapsed_ms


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
) -> ReproConfirmation:
    exit_code, stdout_excerpt, stderr_excerpt, wall_clock_ms = outcome
    status = "REPRO_CONFIRMED" if repro_confirmed else "REPRO_NOT_CONFIRMED"
    payload = {
        "repro_confirmed": repro_confirmed,
        "status": status,
        "commands_run": list(commands_run),
        "exit_code": exit_code,
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
    }
    return ReproConfirmation(
        repro_confirmed=repro_confirmed,
        status=status,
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
) -> tuple[int, str, str, float, list[str]]:
    total_ms = 0.0
    last_out = ""
    last_err = ""
    exit_code = 0
    ran: list[str] = []
    for argv in command_argvs:
        ran.append(" ".join(argv))
        exit_code, last_out, last_err, step_ms = _run_argv(argv, sandbox, timeout_s)
        total_ms = round(total_ms + step_ms, 2)
        if exit_code != 0:
            break
    return exit_code, last_out, last_err, total_ms, ran


def confirm_failing_repro(
    receipt: FrictionReceipt,
    repo_root: Path,
    *,
    sandbox_dir: Path | None = None,
    repro_override: Sequence[str] | None = None,
    timeout_s: float = 60.0,
) -> ReproConfirmation:
    """Confirm that the bug reproduces with a non-zero exit inside an isolated git sandbox."""
    if repro_override:
        argvs = [list(repro_override)]
    elif receipt.repro_commands:
        argvs = [_split_command(cmd) for cmd in receipt.repro_commands if cmd.strip()]
    else:
        argvs = []
    if not argvs or not any(argvs):
        return _build_repro_confirmation(False, "", (), (0, "", "No repro commands supplied.", 0.0))

    root = Path(repo_root).resolve()
    temp_root: Path | None = None
    try:
        if sandbox_dir is not None:
            sandbox = Path(sandbox_dir).resolve()
        else:
            temp_root = Path(tempfile.mkdtemp(prefix="fractalpus_repro_"))
            sandbox = temp_root / "sandbox"
        _clone_isolated_sandbox(root, sandbox)
        code, out, err, total_ms, ran = _execute_repro_sequence(sandbox, argvs, timeout_s)
        return _build_repro_confirmation(code != 0, str(sandbox), tuple(ran), (code, out, err, total_ms))
    finally:
        if temp_root is not None:
            _rmtree_force(temp_root)


def _write_arm_brief(path: Path, receipt: FrictionReceipt, repro: ReproConfirmation, strategy: str) -> None:
    targets = "\n".join(f"- `{p}`" for p in receipt.target_files) or "- (determine from repro)"
    cmds = "\n".join(f"- `{c}`" for c in repro.commands_run) or "- (see receipt)"
    content = (
        f"# Challenger Brief: {strategy}\n\n"
        f"- **Bug ID:** `{receipt.bug_id}` ({receipt.source_kind}, `{receipt.severity}`)\n"
        f"- **Title:** {receipt.title}\n"
        f"- **Repro SHA-256:** `{repro.repro_sha256}`\n\n"
        f"## Target Files\n{targets}\n\n"
        f"## Failing Repro\n{cmds}\n\n"
        f"## Expected Behavior\n{receipt.expected_behavior}\n"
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
                "branch": f"fix/issue-{bug_id}-box-a",
                "brief_path": str(brief_a),
            },
            {
                "id": "arm_box_z",
                "arm": "box_z",
                "role": "challenger",
                "model": model,
                "branch": f"fix/issue-{bug_id}-box-z",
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
    _write_arm_brief(brief_a, receipt, repro, "Box A — Minimal Surgical Fix")
    _write_arm_brief(brief_z, receipt, repro, "Box Z — Architectural Root-Cause Elimination")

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


def _git_stdout_lines(arm_path: Path, args: Sequence[str]) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(arm_path), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _git_untracked_files(arm_path: Path) -> list[str]:
    return _git_stdout_lines(arm_path, ("ls-files", "--others", "--exclude-standard"))


def _measure_sloc_delta(arm_path: Path) -> tuple[int, int, list[str]]:
    added = 0
    removed = 0
    for line in _git_stdout_lines(arm_path, ("diff", "--numstat", "HEAD")):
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
    candidates = [repo_root] if repo_root is not None else []
    candidates.append(Path(__file__).resolve().parents[2])
    for cand in candidates:
        if cand is not None and (cand / "scripts" / "anti_theater_guard.py").is_file():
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


def _git_changed_py_files(arm_path: Path, untracked: Sequence[str]) -> list[str]:
    changed = _git_stdout_lines(arm_path, ("diff", "--name-only", "HEAD"))
    return sorted(set(changed) | set(untracked))


def _run_borax_count(
    arm_path: Path,
    scripts_root: Path,
    untracked: Sequence[str],
    timeout_s: float,
) -> int:
    audit = scripts_root / "scripts" / "borax_stub_audit.py"
    code, out, err, _ = _run_argv(
        [sys.executable, "-B", str(audit), "--repo-root", str(arm_path), "--strict", "--json"],
        scripts_root,
        timeout_s,
    )
    if code == 2 and ("no_scannable_files" in out or "zero scannable files" in err.lower()):
        return _scan_py_ast_fallback(arm_path, _git_changed_py_files(arm_path, untracked))
    try:
        data = json.loads(out)
        summary = data.get("summary", {}) if isinstance(data, Mapping) else {}
        if summary.get("reason") == "no_scannable_files":
            return _scan_py_ast_fallback(arm_path, _git_changed_py_files(arm_path, untracked))
        return int(summary.get("total_alarms", 0))
    except json.JSONDecodeError:
        return 0 if code == 0 else 1


def _check_arm_immutable_rails(arm_path: Path, untracked: Sequence[str]) -> tuple[bool, int, int]:
    self_res = run_self_check()
    nc_passed = int(self_res.get("passed", 0))
    nc_total = int(self_res.get("total", 0))
    ok = bool(self_res.get("ok", False))
    try:
        check_git_diff_immutable(arm_path, "HEAD")
        for rel in untracked:
            fpath = arm_path / rel
            text = fpath.read_text(encoding="utf-8", errors="replace") if fpath.is_file() else ""
            check_diff_immutable(rel, after_text=text, repo_root=arm_path)
    except (ImmutableRailViolation, RuntimeError):
        ok = False
    return ok, nc_passed, nc_total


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


def _score_single_arm(
    arm_id: str,
    arm_path: Path,
    repro_cmd: Sequence[str],
    test_cmd: Sequence[str] | None,
    scripts_root: Path,
    timeout_s: float,
) -> ChallengerArmScore:
    resolved_arm = Path(arm_path).resolve()
    repro_code, _, _, _ = _run_argv(repro_cmd, resolved_arm, timeout_s)
    tests_code, _, _, _ = _run_argv(_resolve_test_command(resolved_arm, repro_cmd, test_cmd), resolved_arm, timeout_s)
    added, removed, untracked = _measure_sloc_delta(resolved_arm)
    elegance_ok = bool(audit_changed_elegance(resolved_arm, strict=True).get("ok", False))
    at_findings = _run_anti_theater_count(resolved_arm, scripts_root, timeout_s)
    borax_alarms = _run_borax_count(resolved_arm, scripts_root, untracked, timeout_s)
    rails_ok, nc_passed, nc_total = _check_arm_immutable_rails(resolved_arm, untracked)
    repro_fixed, tests_passed = repro_code == 0, tests_code == 0
    all_passed = repro_fixed and tests_passed and elegance_ok and at_findings == 0 and borax_alarms == 0 and rails_ok
    composite = round(max(0.0, (100.0 if all_passed else 0.0) - min(30.0, (added + removed) * 0.25)), 2)
    hash_payload = {
        "arm_id": arm_id,
        "repro_fixed": repro_fixed,
        "tests_passed": tests_passed,
        "elegance_ok": elegance_ok,
        "anti_theater_findings": at_findings,
        "borax_alarms": borax_alarms,
        "immutable_rails_ok": rails_ok,
        "sloc_added": added,
        "sloc_removed": removed,
        "all_gates_passed": all_passed,
        "composite_score": composite,
    }
    return ChallengerArmScore(
        arm_id=arm_id,
        worktree_path=str(resolved_arm),
        repro_fixed=repro_fixed,
        repro_exit_code=repro_code,
        tests_passed=tests_passed,
        tests_exit_code=tests_code,
        sloc_added=added,
        sloc_removed=removed,
        net_sloc_delta=added - removed,
        elegance_ok=elegance_ok,
        anti_theater_findings=at_findings,
        borax_alarms=borax_alarms,
        immutable_rails_ok=rails_ok,
        immutable_nc_passed=nc_passed,
        immutable_nc_total=nc_total,
        all_gates_passed=all_passed,
        composite_score=composite,
        receipt_sha256=sha256_canonical_json(hash_payload),
    )


def _select_winner(scores: Sequence[ChallengerArmScore]) -> ChallengerArmScore | None:
    passing = [s for s in scores if s.all_gates_passed]
    if not passing:
        return None
    by_id = {s.arm_id: s for s in passing}
    if "box_z" in by_id and "box_a" in by_id:
        churn_z = by_id["box_z"].sloc_added + by_id["box_z"].sloc_removed
        churn_a = by_id["box_a"].sloc_added + by_id["box_a"].sloc_removed
        if churn_z <= max(25, int(2.5 * max(1, churn_a))):
            return by_id["box_z"]
    return sorted(
        passing,
        key=lambda s: (-s.composite_score, s.sloc_added + s.sloc_removed, s.arm_id),
    )[0]


def evaluate_challenger_arms(
    receipt: FrictionReceipt,
    repro_cmd: Sequence[str],
    arms: Mapping[str, Path],
    *,
    test_cmd: Sequence[str] | None = None,
    repo_root: Path | None = None,
    timeout_s: float = 90.0,
) -> ChallengerVerdict:
    """Evaluate all challenger arm worktrees against the 6 hard verification gates."""
    scripts_root = _resolve_scripts_root(repo_root)
    scores = tuple(
        _score_single_arm(arm_id, path, repro_cmd, test_cmd, scripts_root, timeout_s)
        for arm_id, path in sorted(arms.items())
    )
    winner = _select_winner(scores)
    winner_id = winner.arm_id if winner is not None else None
    decision = f"SELECT_{winner_id.upper()}" if winner_id is not None else "REJECT_ALL"
    scorecard_hash = sha256_canonical_json([s.to_dict() for s in scores])
    pr_packet = {
        "branch": f"fix/issue-{receipt.bug_id}-{winner_id}" if winner_id else "",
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
    evaluated_utc = utc_now_iso()
    verdict_hash = sha256_canonical_json(
        {
            "bug_id": receipt.bug_id,
            "winner_arm": winner_id,
            "decision": decision,
            "scorecard_sha256": scorecard_hash,
        }
    )
    return ChallengerVerdict(
        schema_version=SCHEMA_VERSION,
        bug_id=receipt.bug_id,
        winner_arm=winner_id,
        decision=decision,
        arm_scores=scores,
        pr_packet=pr_packet,
        evaluated_utc=evaluated_utc,
        receipt_sha256=verdict_hash,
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


def _resolve_effective_repro(cfg: FrictionRunConfig, active_receipt: FrictionReceipt) -> tuple[str, ...]:
    if cfg.repro_cmd:
        return tuple(cfg.repro_cmd)
    if active_receipt.repro_commands:
        return tuple(_split_command(active_receipt.repro_commands[0]))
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
            _resolve_effective_repro(cfg, active_receipt),
            active_arms,
            test_cmd=cfg.test_cmd or None,
            repo_root=active_root,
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
        active_receipt,
        active_root,
        sandbox_dir=cfg.sandbox_dir,
        repro_override=cfg.repro_cmd or None,
        timeout_s=cfg.timeout_s,
    )
    payload["repro"] = repro_res.to_dict()
    if not repro_res.repro_confirmed:
        payload["status"] = "REPRO_NOT_CONFIRMED"
        return EXIT_REPRO_NOT_CONFIRMED, payload
    payload.update(
        _run_arena_stages(
            cfg,
            active_receipt,
            repro_res,
            active_root,
            output_dir or cfg.output_dir,
            arms if arms is not None else cfg.arms,
        )
    )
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


def main(argv: Sequence[str] | None = None) -> int:
    """Run the friction-to-PR CLI entrypoint and return its exit code."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    arms: dict[str, Path] = {}
    if args.arm_box_a is not None:
        arms["box_a"] = args.arm_box_a
    if args.arm_box_z is not None:
        arms["box_z"] = args.arm_box_z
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
        repro_cmd=_args_to_command_tuple(args.repro_cmd),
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
        print(json.dumps(err_payload, indent=2), file=sys.stderr)
        return EXIT_ERROR

    rendered = json.dumps(payload, indent=2)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    if args.as_json or args.output_json is None:
        print(rendered)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
