"""Canonical ingestion, normalization, converters, and orchestration for Friction-to-PR."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any

from fractalpus.immune.rail_gate import (
    EXIT_IMMUTABLE_RAIL,
    EXIT_OK,
    RailCheckResult,
    check_immutable_rails_fail_closed,
    normalize_posix_path,
)
from fractalpus.rsi._io import sha256_canonical_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

if TYPE_CHECKING:
    from fractalpus.immune.friction_harvester import VerifiedFriction

SCHEMA_VERSION = "1.0"
EXIT_ERROR = 1
EXIT_REPRO_NOT_CONFIRMED = 2
EXIT_REJECT_ALL = 4
WINNER_TIE_BAND = 2.0

_EXCERPT_LIMIT = 2000
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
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

_SEVERITY_LEVELS: frozenset[str] = frozenset({"critical", "high", "medium", "low"})
_SEVERITY_TO_PRIORITY: dict[str, str] = {
    "critical": "P0",
    "high": "P1",
    "medium": "P2",
    "low": "P3",
}
_PRIORITY_TO_SEVERITY: dict[str, str] = {
    "P0": "critical",
    "P1": "high",
    "P2": "medium",
    "P3": "low",
}

__all__ = [
    "EXIT_ERROR",
    "EXIT_IMMUTABLE_RAIL",
    "EXIT_OK",
    "EXIT_REJECT_ALL",
    "EXIT_REPRO_NOT_CONFIRMED",
    "SCHEMA_VERSION",
    "WINNER_TIE_BAND",
    "ChallengerArmScore",
    "ChallengerVerdict",
    "FrictionReceipt",
    "FrictionRunConfig",
    "RailCheckResult",
    "ReproConfirmation",
    "_default_challenger_model",
    "extract_markdown_section",
    "extract_repo_paths",
    "extract_repro_commands",
    "extract_severity",
    "ingest_friction_candidate",
    "ingest_github_issue",
    "ingest_graveyard_scar",
    "load_friction_receipt",
    "main",
    "normalize_posix_path",
    "normalize_severity",
    "priority_to_severity",
    "receipt_to_verified_friction",
    "run_friction_to_pr",
    "severity_to_priority",
    "verified_friction_to_receipt",
]


def _emit_pipeline_core_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.immune.pipeline_core"
    consumer_id = "fractalpus.immune.arena_consumer"
    surface = "session_start"
    event = "friction_pipeline_core_ingestion_normalized"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{surface}:{event}",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, "action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _default_challenger_model() -> str:
    """Resolve the default challenger model slug dynamically without hardcoding."""
    try:
        from fractalpus.config_loader import MODEL_SLUG_GEMINI_4_NEON_HIGH

        if isinstance(MODEL_SLUG_GEMINI_4_NEON_HIGH, str) and MODEL_SLUG_GEMINI_4_NEON_HIGH.strip():
            return MODEL_SLUG_GEMINI_4_NEON_HIGH.strip()
    except Exception:
        pass
    cfg_path = Path(__file__).resolve().parents[2] / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            models = data.get("models") if isinstance(data, Mapping) else None
            if isinstance(models, Mapping):
                l1_model = models.get("l1")
                if isinstance(l1_model, str) and l1_model.strip():
                    return l1_model.strip()
        except Exception:
            pass
    return "default"


@dataclass(frozen=True)
class FrictionReceipt:
    """Normalized representation of an ingested GitHub issue, scar, or candidate."""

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

    def __post_init__(self) -> None:
        if (
            isinstance(self.wall_clock_ms, bool)
            or not isinstance(self.wall_clock_ms, (int, float))
            or not math.isfinite(float(self.wall_clock_ms))
            or float(self.wall_clock_ms) < 0.0
        ):
            raise ValueError(
                f"wall_clock_ms must be a finite non-negative number, got {self.wall_clock_ms!r}"
            )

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

    def __post_init__(self) -> None:
        if (
            isinstance(self.composite_score, bool)
            or not isinstance(self.composite_score, (int, float))
            or not math.isfinite(float(self.composite_score))
        ):
            raise ValueError(
                f"composite_score must be a finite number, got {self.composite_score!r}"
            )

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
    model: str = field(default_factory=_default_challenger_model)
    timeout_s: float = 60.0
    arms: Mapping[str, Path] | None = None
    sandbox_dir: Path | None = None
    output_json: Path | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.timeout_s, bool)
            or not isinstance(self.timeout_s, (int, float))
            or not math.isfinite(float(self.timeout_s))
            or float(self.timeout_s) <= 0.0
        ):
            raise ValueError(
                f"timeout_s must be a finite positive number, got {self.timeout_s!r}"
            )


def normalize_severity(raw: Any, *, default: str = "medium") -> str:
    """Normalize arbitrary severity or priority labels to critical/high/medium/low."""
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in _SEVERITY_LEVELS:
            return lowered
        if lowered in {"p0", "sev0", "blocker", "fatal"}:
            return "critical"
        if lowered in {"p1", "sev1", "major", "severe"}:
            return "high"
        if lowered in {"p2", "sev2", "moderate"}:
            return "medium"
        if lowered in {"p3", "sev3", "minor", "info"}:
            return "low"
    return default


def severity_to_priority(severity: str) -> str:
    """Map canonical immune severity (critical/high/medium/low) to P0..P3."""
    return _SEVERITY_TO_PRIORITY.get(normalize_severity(severity), "P2")


def priority_to_severity(priority: str) -> str:
    """Map P0..P3 priority to canonical immune severity (critical/high/medium/low)."""
    cleaned = str(priority).strip().upper()
    if cleaned in _PRIORITY_TO_SEVERITY:
        return _PRIORITY_TO_SEVERITY[cleaned]
    return normalize_severity(priority)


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


def extract_repo_paths(text: str) -> list[str]:
    """Extract plausible relative repository file paths from freeform text."""
    if not text:
        return []
    scrubbed = _URL_RE.sub(" ", text)
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str, *, has_slash: bool) -> None:
        norm = normalize_posix_path(raw)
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


def extract_markdown_section(body: str, heading_pattern: str) -> str:
    """Extract the body of the first markdown section whose heading matches."""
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


def extract_repro_commands(body: str) -> tuple[str, ...]:
    """Extract shell commands from fenced code blocks under the repro section."""
    section = extract_markdown_section(body, r"\b(?:exact\s+)?repro(?:duction)?\b")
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


def extract_severity(labels: Any, title: str, body: str) -> str:
    """Extract P0..P3 priority from GitHub issue labels, title, or body."""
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
        return tuple(
            dict.fromkeys(
                normalize_posix_path(str(p)) for p in explicit if normalize_posix_path(str(p))
            )
        )
    targeted_chunks = [title, expected_text]
    targeted_chunks.extend(m.group(1) for m in _TARGET_LINE_RE.finditer(body))
    paths: list[str] = []
    seen: set[str] = set()
    for chunk in targeted_chunks:
        for item in extract_repo_paths(chunk):
            if item not in seen:
                seen.add(item)
                paths.append(item)
    if paths:
        return tuple(paths)
    return tuple(extract_repo_paths(body))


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


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return ()


def ingest_github_issue(issue_payload: Mapping[str, Any]) -> FrictionReceipt:
    """Parse a GitHub issue JSON payload into a normalized FrictionReceipt."""
    bug_id = str(issue_payload.get("number") or issue_payload.get("bug_id") or "unknown")
    title = str(issue_payload.get("title") or "").strip()
    body = str(issue_payload.get("body") or "").strip()
    severity = extract_severity(issue_payload.get("labels"), title, body)
    expected = extract_markdown_section(body, r"\bexpected\s+(?:fix|behavior)\b") or title
    target_files = _select_issue_target_files(issue_payload, title, body, expected)
    repro_commands = extract_repro_commands(body)
    repro_match = re.search(
        r"^#{1,4}\s*(?:exact\s+)?repro(?:duction)?\b",
        body,
        re.IGNORECASE | re.MULTILINE,
    )
    observed = (body[: repro_match.start()].strip() if repro_match else body)[:_EXCERPT_LIMIT]
    receipt = _finalize_receipt(
        bug_id,
        "github_issue",
        title,
        severity,
        (target_files, repro_commands, expected, observed, body),
    )
    _emit_pipeline_core_decision_effect(
        action="ingest_github_issue",
        before="raw_github_issue",
        after=f"normalized:{receipt.bug_id}",
        receipt_id=receipt.raw_sha256,
        effective=True,
        ops_dir=None,
        detail={"source_kind": receipt.source_kind, "bug_id": receipt.bug_id},
    )
    return receipt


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
    target_files = tuple(
        dict.fromkeys(
            normalize_posix_path(p) for p in _normalize_str_tuple(raw_files) if normalize_posix_path(p)
        )
    )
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
    receipt = _finalize_receipt(
        bug_id,
        "graveyard_scar",
        title,
        severity,
        (target_files, repro_commands, expected, observed, body),
    )
    _emit_pipeline_core_decision_effect(
        action="ingest_graveyard_scar",
        before="raw_graveyard_scar",
        after=f"normalized:{receipt.bug_id}",
        receipt_id=receipt.raw_sha256,
        effective=True,
        ops_dir=None,
        detail={"source_kind": receipt.source_kind, "bug_id": receipt.bug_id},
    )
    return receipt


def ingest_friction_candidate(candidate_record: Mapping[str, Any]) -> FrictionReceipt:
    """Parse a .ops/friction_candidates.jsonl record into a normalized FrictionReceipt."""
    bug_id = str(
        candidate_record.get("candidate_id")
        or candidate_record.get("friction_id")
        or candidate_record.get("id")
        or candidate_record.get("fingerprint")
        or "unknown_candidate"
    )
    title = str(
        candidate_record.get("title")
        or candidate_record.get("summary")
        or candidate_record.get("symptom")
        or candidate_record.get("message")
        or bug_id
    ).strip()
    raw_sev = candidate_record.get("severity") or candidate_record.get("priority") or "medium"
    severity = severity_to_priority(normalize_severity(raw_sev))
    raw_files = (
        candidate_record.get("file_scope")
        or candidate_record.get("target_files")
        or candidate_record.get("files_touched")
        or candidate_record.get("files")
        or ()
    )
    target_files = tuple(
        dict.fromkeys(
            normalize_posix_path(p) for p in _normalize_str_tuple(raw_files) if normalize_posix_path(p)
        )
    )
    repro_commands = _normalize_str_tuple(
        candidate_record.get("repro_commands") or candidate_record.get("repro_cmd") or ()
    )
    expected = str(
        candidate_record.get("expected_behavior")
        or candidate_record.get("advice")
        or title
    ).strip()
    observed = str(
        candidate_record.get("observed_evidence")
        or candidate_record.get("symptom")
        or candidate_record.get("error")
        or candidate_record.get("evidence")
        or ""
    ).strip()[:_EXCERPT_LIMIT]
    body = json.dumps(dict(candidate_record), sort_keys=True, ensure_ascii=False)
    receipt = _finalize_receipt(
        bug_id,
        "friction_candidate",
        title,
        severity,
        (target_files, repro_commands, expected, observed, body),
    )
    _emit_pipeline_core_decision_effect(
        action="ingest_friction_candidate",
        before="raw_friction_candidate",
        after=f"normalized:{receipt.bug_id}",
        receipt_id=receipt.raw_sha256,
        effective=True,
        ops_dir=None,
        detail={"source_kind": receipt.source_kind, "bug_id": receipt.bug_id},
    )
    return receipt


def verified_friction_to_receipt(friction: VerifiedFriction) -> FrictionReceipt:
    """Convert an immune ``VerifiedFriction`` into a pipeline ``FrictionReceipt``."""
    raw_ctx = friction.raw_context if isinstance(friction.raw_context, Mapping) else {}
    repro_commands = _normalize_str_tuple(
        raw_ctx.get("repro_commands") or raw_ctx.get("repro_cmd") or ()
    )
    expected = str(raw_ctx.get("expected_behavior") or raw_ctx.get("advice") or friction.title).strip()
    observed = str(friction.symptom or "").strip()[:_EXCERPT_LIMIT]
    body = json.dumps(friction.to_dict(), sort_keys=True, ensure_ascii=False)
    return _finalize_receipt(
        friction.friction_id,
        friction.source,
        friction.title,
        severity_to_priority(friction.severity),
        (friction.file_scope, repro_commands, expected, observed, body),
    )


def receipt_to_verified_friction(
    receipt: FrictionReceipt,
    *,
    evidence_path: str = "",
    recurrence_count: int = 1,
    tags: Sequence[str] = (),
) -> VerifiedFriction:
    """Convert a pipeline ``FrictionReceipt`` into an immune ``VerifiedFriction``."""
    from fractalpus.immune.friction_harvester import VerifiedFriction

    norm_tags = tuple(
        dict.fromkeys(str(t).strip().lower() for t in tags if str(t).strip())
    ) or (receipt.source_kind,)
    return VerifiedFriction(
        friction_id=receipt.bug_id,
        source=receipt.source_kind,
        title=receipt.title,
        symptom=receipt.observed_evidence or receipt.title,
        file_scope=receipt.target_files,
        severity=priority_to_severity(receipt.severity),
        receipt_sha256=receipt.raw_sha256,
        evidence_path=evidence_path,
        recurrence_count=max(1, int(recurrence_count)),
        tags=norm_tags,
        raw_context={
            "expected_behavior": receipt.expected_behavior,
            "repro_commands": list(receipt.repro_commands),
        },
    )


def _load_scar_record(path: Path, scar_id: str | None) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Malformed JSONL at {path}:{line_no}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object at {path}:{line_no}, got {type(parsed).__name__}")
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
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh issue view failed (exit {proc.returncode}): {proc.stderr.strip()}")
        payload = json.loads(proc.stdout)
        if not isinstance(payload, Mapping):
            raise ValueError(f"Expected JSON object from gh issue view for #{gh_issue}")
        return ingest_github_issue(payload)
    if scar_jsonl_path is not None:
        return ingest_graveyard_scar(_load_scar_record(Path(scar_jsonl_path), scar_id))
    raise ValueError("Provide one of issue_json_path, gh_issue, or scar_jsonl_path.")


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
    from fractalpus.immune.arena_runner import split_command

    if cfg.repro_commands:
        return cfg.repro_commands
    if cfg.repro_cmd:
        return (tuple(cfg.repro_cmd),)
    if active_receipt.repro_commands:
        return tuple(
            tuple(split_command(cmd)) for cmd in active_receipt.repro_commands if cmd.strip()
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
    from fractalpus.immune.arena_runner import (
        evaluate_challenger_arms,
        generate_challenger_manifest,
    )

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
    from fractalpus.immune.arena_runner import confirm_failing_repro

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
    run_ops_dir = (active_root / ".ops") if (active_root / ".ops").is_dir() else None
    if not rail_res.allowed:
        payload["status"] = "BLOCKED_IMMUTABLE_RAIL"
        _emit_pipeline_core_decision_effect(
            action="run_friction_to_pr",
            before="raw_friction_run",
            after=str(payload["status"]),
            receipt_id=str(rail_res.receipt_sha256),
            effective=True,
            ops_dir=run_ops_dir,
            detail={
                "pipeline_exit_code": EXIT_IMMUTABLE_RAIL,
                "status": str(payload["status"]),
                "bug_id": active_receipt.bug_id,
            },
        )
        return EXIT_IMMUTABLE_RAIL, payload
    repro_res = confirm_failing_repro(
        active_receipt,
        active_root,
        sandbox_dir=cfg.sandbox_dir,
        repro_override=cfg.repro_commands or (cfg.repro_cmd or None),
        timeout_s=cfg.timeout_s,
    )
    payload["repro"] = repro_res.to_dict()
    if not repro_res.repro_confirmed:
        payload["status"] = repro_res.status
        exit_code = EXIT_ERROR if repro_res.status == "SANDBOX_DIR_NOT_EMPTY" else EXIT_REPRO_NOT_CONFIRMED
        _emit_pipeline_core_decision_effect(
            action="run_friction_to_pr",
            before="raw_friction_run",
            after=str(payload["status"]),
            receipt_id=str(rail_res.receipt_sha256),
            effective=True,
            ops_dir=run_ops_dir,
            detail={
                "pipeline_exit_code": exit_code,
                "status": str(payload["status"]),
                "bug_id": active_receipt.bug_id,
            },
        )
        return exit_code, payload
    extras = _run_arena_stages(
        cfg,
        active_receipt,
        repro_res,
        active_root,
        output_dir or cfg.output_dir,
        arms if arms is not None else cfg.arms,
    )
    payload.update(extras)
    verdict_dict = extras.get("verdict")
    if isinstance(verdict_dict, Mapping) and verdict_dict.get("decision") == "REJECT_ALL":
        payload["status"] = "REJECT_ALL"
        _emit_pipeline_core_decision_effect(
            action="run_friction_to_pr",
            before="raw_friction_run",
            after=str(payload["status"]),
            receipt_id=str(rail_res.receipt_sha256),
            effective=True,
            ops_dir=run_ops_dir,
            detail={
                "pipeline_exit_code": EXIT_REJECT_ALL,
                "status": str(payload["status"]),
                "bug_id": active_receipt.bug_id,
            },
        )
        return EXIT_REJECT_ALL, payload
    payload["status"] = "OK"
    _emit_pipeline_core_decision_effect(
        action="run_friction_to_pr",
        before="raw_friction_run",
        after=str(payload["status"]),
        receipt_id=str(rail_res.receipt_sha256),
        effective=True,
        ops_dir=run_ops_dir,
        detail={
            "pipeline_exit_code": EXIT_OK,
            "status": str(payload["status"]),
            "bug_id": active_receipt.bug_id,
        },
    )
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
    parser.add_argument("--model", type=str, default=_default_challenger_model())
    parser.add_argument("--timeout-s", type=float, default=60.0)
    parser.add_argument("--arm-box-a", type=Path, default=None)
    parser.add_argument("--arm-box-z", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--output-json", type=Path, default=None)
    return parser


def _args_to_command_tuple(raw_items: Sequence[str]) -> tuple[str, ...]:
    from fractalpus.immune.arena_runner import split_command

    if not raw_items:
        return ()
    if len(raw_items) == 1:
        return tuple(split_command(raw_items[0]))
    return tuple(raw_items)


def _args_to_command_tuples(raw_items: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    from fractalpus.immune.arena_runner import split_command

    return tuple(tuple(split_command(item)) for item in raw_items if item.strip())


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
