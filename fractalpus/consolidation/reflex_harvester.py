"""Sleep-consolidation reflex harvester: graveyard antibodies and trace SmartScripts.

Pure Python 3.10+ stdlib implementation (plus sibling ``fractalpus.smartscripts``
interfaces) providing:

- ``harvest_graveyard_antibodies``: fail-closed ``NC-RSI-1`` scar harvesting from
  runtime friction logs, RSI deopt bailout events, optional receipt files, bug
  issue payloads, and optional closed GitHub ``type:bug`` issues.
- ``compile_traces_to_smartscripts``: O(N) streaming motif compiler transforming
  v1.0/v2.0 ``cognitive_traces.jsonl`` sessions into SHA-256-sealed, LF-normalized,
  2x-shadow-parity-verified SmartScript packages.
- ``run_reflex_harvest``: combined orchestration returning a JSON-serializable report.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import pprint
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

from fractalpus.smartscripts._primitives import InputParamSpec, SkillCondition
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.runtime import update_capability_index
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_SCAR_TTL_DAYS",
    "DEFAULT_SCAR_TTL_WAVES",
    "PROVENANCE_LIVE",
    "PROVENANCE_DRY_RUN_PREVIEW",
    "PROVENANCE_SHADOW_DRY_RUN",
    "HarvestedScar",
    "GraveyardHarvestReport",
    "CompiledSmartScriptCandidate",
    "TraceCompilerReport",
    "harvest_graveyard_antibodies",
    "compile_traces_to_smartscripts",
    "run_reflex_harvest",
]

SCHEMA_VERSION = "1.0"
DEFAULT_SCAR_TTL_DAYS = 14
DEFAULT_SCAR_TTL_WAVES = 3
PROVENANCE_LIVE = "live_execution"
PROVENANCE_DRY_RUN_PREVIEW = "dry_run_preview"
PROVENANCE_SHADOW_DRY_RUN = "shadow_dry_run"

_GRAVEYARD_SCHEMA_VERSION = "2.0"
_MAX_ACTIVE_SCARS = 200
_MAX_ADVICE_CHARS = 1600
_SESSION_GAP_SECONDS = 120
_MIN_MOTIF_LEN = 2
_MAX_MOTIF_LEN = 5
_SHADOW_TIMEOUT_S = 10

_VALID_SOURCES: frozenset[str] = frozenset(
    {"tool_failure", "ci_failure", "astra_catch", "deopt_bailout", "manual"}
)
_VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
_INACTIVE_SCAR_STATES: frozenset[str] = frozenset(
    {"expired", "superseded", "retired", "inactive", "archived", "quarantined"}
)
_UNHEALTHY_SCRIPT_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled", "inactive", "broken", "failed"}
)
_BUILTIN_FLEET_SKILL_IDS: frozenset[str] = frozenset(
    {
        "merge-closeout",
        "ci-unblock",
        "seed-epic-tree",
        "retire-and-prune",
        "pre-pr-verify",
        "shift-rotate",
    }
)
_TRIVIAL_NOOP_COMMANDS: frozenset[str] = frozenset({"echo", "true", "pass", ":", "nop"})
_FORBIDDEN_AST_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_AST_IMPORTS: frozenset[str] = frozenset(
    {"ctypes", "pickle", "marshal", "pty", "socket"}
)

_SHA256_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_INLINE_SHA256_RE = re.compile(r"\bsha256:([0-9a-fA-F]{64})\b", re.IGNORECASE)
_INLINE_SHA256_ANY_RE = re.compile(r"\bsha256:([0-9a-zA-Z._-]+)", re.IGNORECASE)
_FILE_LINE_RE = re.compile(r"(?<![A-Za-z0-9_:])([\w./\\-]+\.[A-Za-z][A-Za-z0-9]{0,7}:\d+)(?!\d)")
_EXIT_CODE_TEXT_RE = re.compile(r"\b(?:exit(?:[_\s-]?code)?|rc)\s*[=:]\s*(-?\d+)\b", re.IGNORECASE)
_CMD_TEXT_RE = re.compile(r"(?:^|\n)\s*(?:command|cmd)\s*[:=]\s*(.+)", re.IGNORECASE)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9._-]+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NON_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "not",
        "was",
        "are",
        "has",
        "have",
        "had",
        "but",
        "all",
        "any",
        "can",
        "use",
        "run",
        "when",
        "after",
        "before",
        "into",
        "over",
        "under",
        "via",
        "new",
        "old",
        "true",
        "false",
        "none",
        "null",
    }
)
_FORBIDDEN_STEP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_or_credential",
        re.compile(
            r"(?:\b(?:api[_-]?key|secret|password|passwd|credential|bearer|private[_-]?key|"
            r"aws[_-]?secret|access[_-]?token|auth[_-]?token)\b|gh[pousr]_[A-Za-z0-9]{8,}|"
            r"\bsk-[A-Za-z0-9_-]{8,})",
            re.IGNORECASE,
        ),
    ),
    ("dotenv_access", re.compile(r"(?:^|[\s/\\])\.env(?:\b|[._-])", re.IGNORECASE)),
    (
        "force_push",
        re.compile(r"\bgit\s+push\b.*(?:\s--force(?:-with-lease)?\b|\s-f\b)", re.IGNORECASE),
    ),
    ("destructive_rm", re.compile(r"\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)\b", re.IGNORECASE)),
    ("hard_reset", re.compile(r"\breset\s+--hard\b", re.IGNORECASE)),
    (
        "billable_cloud_deploy",
        re.compile(
            r"(?:\bterraform\s+(?:apply|destroy)\b|"
            r"\baws\s+(?:s3|ec2|ecs|eks|lambda|cloudformation|deploy|rds|iam)\b|"
            r"\bgcloud\s+|\baz\s+(?:webapp|deployment|vm|group)\b|"
            r"\bkubectl\s+(?:apply|delete|deploy)\b)",
            re.IGNORECASE,
        ),
    ),
    ("dynamic_eval_exec", re.compile(r"\b(?:eval|exec)\s*\(", re.IGNORECASE)),
    ("command_substitution", re.compile(r"(?:\$\(|`)")),
    (
        "destructive_pipe",
        re.compile(
            r"\|\s*(?:sh|bash|zsh|dash|cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh(?:\.exe)?|"
            r"iex|invoke-expression|python[0-9.]*\s+-c)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "dangerous_shell_chaining",
        re.compile(
            r"(?:&&|\|\||;)\s*(?:rm\s+-[a-z]*r|del\s+/[sqf]|remove-item\b.*-recurse|"
            r"curl\b.*\|\s*(?:sh|bash|iex)|wget\b.*\|\s*(?:sh|bash|iex)|"
            r"git\s+push\b.*(?:-f|--force)|git\s+reset\s+--hard|iex\b|"
            r"invoke-expression\b|chmod\s+777|sudo\b)",
            re.IGNORECASE,
        ),
    ),
)

_CANONICAL_WORKFLOWS: tuple[dict[str, Any], ...] = (
    {
        "skill_id": "hygiene-preflight",
        "workflow_name": "Hygiene Preflight",
        "description": "Deterministic read-only hygiene preflight distilled from recurring trace motifs.",
        "match_groups": (
            frozenset(
                {
                    "git_status",
                    "git_diff",
                    "read_file",
                    "search",
                    "lint",
                    "run_command:git",
                    "run_command:select-string",
                }
            ),
            frozenset(
                {
                    "pytest",
                    "python",
                    "run_command:python",
                    "run_command:pytest",
                    "run_command:git",
                    "read_file",
                }
            ),
        ),
        "skeleton_groups": (
            (
                "check_public_hygiene",
                "anti_theater_guard",
                "borax_stub_audit",
                "git status",
                "git diff",
                "pytest",
                "unittest",
            ),
            (
                "check_public_hygiene",
                "anti_theater_guard",
                "borax_stub_audit",
                "git status",
                "git diff",
                "pytest",
                "unittest",
            ),
        ),
        "exclude_skeleton_substrings": (
            "fractalpus bus",
            "bus launch",
            "bus watch",
            "bus retire",
            "bus status",
            "org_bus.py",
        ),
        "keywords": (
            "hygiene",
            "anti_theater",
            "borax_stub",
            "lint",
            "pytest",
            "unittest",
            "git_status",
            "git_diff",
        ),
        "steps": (
            ("hygiene.inspect_status", "python_callable", {"check": "git_status"}),
            ("hygiene.verify_rules", "python_callable", {"check": "repo_hygiene"}),
        ),
    },
    {
        "skill_id": "worktree-cleanup",
        "workflow_name": "Worktree Cleanup",
        "description": "Deterministic dry-run worktree inspection and cleanup planning workflow.",
        "match_groups": (
            frozenset({"worktree", "git_worktree"}),
            frozenset(
                {
                    "branch",
                    "prune",
                    "remove",
                    "git_branch",
                    "git_prune",
                    "git_status",
                    "run_command:git",
                }
            ),
        ),
        "skeleton_groups": (
            ("git worktree",),
            (
                "git branch",
                "git prune",
                "git status",
                "git worktree remove",
                "git worktree prune",
            ),
        ),
        "exclude_skeleton_substrings": (
            "write-host",
            "echo ",
            "print(",
            "select-string",
        ),
        "keywords": ("worktree", "prune", "branch"),
        "steps": (
            ("worktree.list_registered", "python_callable", {"mode": "inspect"}),
            ("worktree.plan_cleanup", "python_callable", {"mode": "plan_dry_run"}),
        ),
    },
    {
        "skill_id": "delta-gate-check",
        "workflow_name": "Delta Gate Check",
        "description": "Deterministic changed-scope test and diff verification gate.",
        "match_groups": (
            frozenset({"git_diff", "edit_file", "write_file", "run_command:git", "read_file"}),
            frozenset({"pytest", "python", "run_command:python", "run_command:pytest"}),
        ),
        "skeleton_groups": (
            ("git diff", "diff --", "edit_file", "write_file"),
            ("pytest", "unittest", "delta_gate", "delta-gate"),
        ),
        "keywords": ("pytest", "python", "diff", "edit_file", "write_file"),
        "steps": (
            ("delta_gate.collect_changes", "python_callable", {"scope": "changed_files"}),
            ("delta_gate.evaluate_checks", "python_callable", {"scope": "targeted_tests"}),
        ),
    },
    {
        "skill_id": "board-close-tree",
        "workflow_name": "Board Close Tree",
        "description": "Deterministic GitHub board and PR closeout verification sequence.",
        "match_groups": (
            frozenset({"gh", "run_command:gh", "run_command:fractalpus"}),
            frozenset({"gh", "run_command:gh", "run_command:git", "run_command:fractalpus"}),
        ),
        "skeleton_groups": (
            (
                "fractalpus board",
                "gh issue close",
                "gh issue edit",
                "gh pr merge",
                "gh pr close",
            ),
            (
                "fractalpus board",
                "gh issue close",
                "gh issue edit",
                "gh pr merge",
                "gh pr close",
            ),
        ),
        "exclude_skeleton_substrings": (
            "gh pr view",
            "gh pr checks",
            "gh pr list",
            "gh pr diff",
            "gh issue view",
            "gh issue list",
        ),
        "keywords": ("gh_issue", "gh_pr", "fractalpus_board", "board"),
        "steps": (
            ("board.audit_open_items", "python_callable", {"state": "open"}),
            ("board.prepare_close_plan", "python_callable", {"mode": "dry_run"}),
        ),
    },
    {
        "skill_id": "svg-visual-qa",
        "workflow_name": "SVG Visual QA",
        "description": "Deterministic SVG inspection and visual QA preflight workflow.",
        "match_groups": (
            frozenset({"svg", "read_file", "run_command:python"}),
            frozenset({"qa", "visual", "render", "svg", "read_file", "run_command:python"}),
        ),
        "skeleton_groups": (
            (".svg", "svg"),
            ("visual", "render", "screenshot", "playwright", "qa"),
        ),
        "keywords": ("svg", "render", "visual", "screenshot"),
        "steps": (
            ("svg_qa.validate_xml", "python_callable", {"format": "svg"}),
            ("svg_qa.check_bounds", "python_callable", {"check": "viewport_and_text"}),
        ),
    },
)

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class HarvestedScar:
    """Receipt-verified v2.0 graveyard scar promoted by the reflex harvester."""

    schema_version: str
    event: str
    id: str
    scar_id: str
    fingerprint: str
    created_utc: str
    valid_from: str
    expires_utc: str
    valid_to: str
    ttl_days: int
    ttl_waves: int
    invalid_at: str | None
    superseded_by: str | None
    trust_tier: str
    state: str
    status: str
    antibody_state: str
    active: bool
    severity: str
    source: str
    title: str
    symptom: str
    symptom_pattern: str
    antibody_advice: str
    do_instead: str
    falsifying_receipt_sha256: str
    falsifying_receipt: str
    file_line: str
    command: str
    exit_code: int | None
    globs: list[str] = field(default_factory=list)
    owned_globs: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    trigger_matcher: dict[str, Any] = field(default_factory=dict)
    hit_count: int = 1
    prevented_count: int = 0
    override_count: int = 0
    firing_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event": self.event,
            "id": self.id,
            "scar_id": self.scar_id,
            "fingerprint": self.fingerprint,
            "created_utc": self.created_utc,
            "valid_from": self.valid_from,
            "expires_utc": self.expires_utc,
            "valid_to": self.valid_to,
            "ttl_days": int(self.ttl_days),
            "ttl_waves": int(self.ttl_waves),
            "invalid_at": self.invalid_at,
            "superseded_by": self.superseded_by,
            "trust_tier": self.trust_tier,
            "state": self.state,
            "status": self.status,
            "antibody_state": self.antibody_state,
            "active": bool(self.active),
            "severity": self.severity,
            "source": self.source,
            "title": self.title,
            "symptom": self.symptom,
            "symptom_pattern": self.symptom_pattern,
            "antibody_advice": self.antibody_advice,
            "do_instead": self.do_instead,
            "falsifying_receipt_sha256": self.falsifying_receipt_sha256,
            "falsifying_receipt": self.falsifying_receipt,
            "file_line": self.file_line,
            "command": self.command,
            "exit_code": self.exit_code,
            "globs": list(self.globs),
            "owned_globs": list(self.owned_globs),
            "tags": list(self.tags),
            "tools": list(self.tools),
            "trigger_matcher": dict(self.trigger_matcher),
            "hit_count": int(self.hit_count),
            "prevented_count": int(self.prevented_count),
            "override_count": int(self.override_count),
            "firing_count": int(self.firing_count),
        }


@dataclass
class GraveyardHarvestReport:
    """Summary report returned by ``harvest_graveyard_antibodies``."""

    schema_version: str
    dry_run: bool
    ops_dir: str
    sources_scanned: list[str]
    candidates_seen: int
    scars_promoted: int
    scars_deduplicated: int
    scars_rejected_unverified: int
    scars_expired: int
    active_scars_count: int
    graveyard_path: str
    index_path: str
    promoted_scars: list[dict[str, Any]]
    rejected_reasons: list[dict[str, str]]
    elapsed_ms: float
    rejection_summary: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dry_run": bool(self.dry_run),
            "ops_dir": self.ops_dir,
            "sources_scanned": list(self.sources_scanned),
            "candidates_seen": int(self.candidates_seen),
            "scars_promoted": int(self.scars_promoted),
            "scars_deduplicated": int(self.scars_deduplicated),
            "scars_rejected_unverified": int(self.scars_rejected_unverified),
            "scars_expired": int(self.scars_expired),
            "active_scars_count": int(self.active_scars_count),
            "graveyard_path": self.graveyard_path,
            "index_path": self.index_path,
            "promoted_scars": list(self.promoted_scars),
            "rejected_reasons": list(self.rejected_reasons),
            "rejection_summary": dict(self.rejection_summary),
            "warnings": list(self.warnings),
            "elapsed_ms": float(self.elapsed_ms),
        }


@dataclass
class CompiledSmartScriptCandidate:
    """Compiled and 2x-shadow-verified SmartScript candidate."""

    skill_id: str
    workflow_name: str
    version: int
    provenance: str
    step_count: int
    occurrences: int
    motif: list[str]
    script_sha256: str
    manifest_sha256: str
    shadow_verified: bool
    canonical: bool
    skill_dir: str
    manifest: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "version": int(self.version),
            "provenance": self.provenance,
            "step_count": int(self.step_count),
            "occurrences": int(self.occurrences),
            "motif": list(self.motif),
            "script_sha256": self.script_sha256,
            "manifest_sha256": self.manifest_sha256,
            "shadow_verified": bool(self.shadow_verified),
            "canonical": bool(self.canonical),
            "skill_dir": self.skill_dir,
            "manifest": dict(self.manifest),
        }


@dataclass
class TraceCompilerReport:
    """Summary report returned by ``compile_traces_to_smartscripts``."""

    schema_version: str
    dry_run: bool
    traces_path: str
    smartscripts_dir: str
    lines_scanned: int
    corrupt_lines_skipped: int
    sessions_segmented: int
    motifs_discovered: int
    candidates_compiled: int
    candidates_shadow_verified: int
    candidates_rejected: int
    skills_written: list[str]
    scan_elapsed_ms: float
    total_elapsed_ms: float
    candidates: list[dict[str, Any]]
    rejected_reasons: list[dict[str, str]]
    capability_index_path: str
    rejected_samples: list[dict[str, str]] = field(default_factory=list)
    rejected_by_reason: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dry_run": bool(self.dry_run),
            "traces_path": self.traces_path,
            "smartscripts_dir": self.smartscripts_dir,
            "lines_scanned": int(self.lines_scanned),
            "corrupt_lines_skipped": int(self.corrupt_lines_skipped),
            "sessions_segmented": int(self.sessions_segmented),
            "motifs_discovered": int(self.motifs_discovered),
            "candidates_compiled": int(self.candidates_compiled),
            "candidates_shadow_verified": int(self.candidates_shadow_verified),
            "candidates_rejected": int(self.candidates_rejected),
            "skills_written": list(self.skills_written),
            "scan_elapsed_ms": float(self.scan_elapsed_ms),
            "total_elapsed_ms": float(self.total_elapsed_ms),
            "candidates": list(self.candidates),
            "rejected_reasons": list(self.rejected_reasons),
            "rejected_samples": list(self.rejected_samples),
            "rejected_by_reason": dict(self.rejected_by_reason),
            "capability_index_path": self.capability_index_path,
        }


# ---------------------------------------------------------------------------
# Shared IO, Locking & Normalization Helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file_hex(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _collapse_ws(text: Any) -> str:
    return " ".join(str(text or "").split())


def _truncate(text: Any, limit: int) -> str:
    cleaned = _collapse_ws(text)
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 3:
        return cleaned[:limit]
    return cleaned[: limit - 3].rstrip() + "..."


def _slugify(text: str, max_len: int = 28) -> str:
    slug = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    if not slug:
        return "workflow"
    return slug[:max_len].strip("-") or "workflow"


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _atomic_write_text_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _normalize_lf(text).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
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


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    _atomic_write_text_lf(path, rendered)


@contextmanager
def _cross_process_lock(lock_path: Path, timeout_s: float = 5.0) -> Iterator[None]:
    """Acquire an exclusive cross-process lock using msvcrt/fcntl with O_EXCL fallback."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    if _msvcrt is not None or _fcntl is not None:
        fd = -1
        acquired = False
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            if _msvcrt is not None:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                        time.sleep(0.01)
            else:
                while True:
                    try:
                        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                        acquired = True
                        break
                    except (OSError, BlockingIOError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                        time.sleep(0.01)
            yield
            return
        finally:
            if acquired and fd >= 0:
                try:
                    if _msvcrt is not None:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                    elif _fcntl is not None:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    # Fallback exclusive lock file when neither msvcrt nor fcntl is available.
    stale_after_s = max(10.0, float(timeout_s) * 4.0)
    fd = -1
    try:
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > stale_after_s:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                time.sleep(0.01)
        yield
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_exact_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    out.append(name)
            else:
                text = str(item or "").strip()
                if text:
                    out.append(text)
        return out
    return []


# ---------------------------------------------------------------------------
# Part 1: Graveyard Antibody Harvester (NC-RSI-1 Fail-Closed)
# ---------------------------------------------------------------------------


def _normalize_sha256(value: str) -> str | None:
    raw = value.strip()
    if not raw or not _SHA256_HEX_RE.match(raw):
        return None
    hex_part = raw.split(":", 1)[1] if raw.lower().startswith("sha256:") else raw
    return f"sha256:{hex_part.lower()}"


def _normalize_command_pattern(command: str) -> str:
    cleaned = _collapse_ws(command).lower()
    if not cleaned:
        return ""
    cleaned = re.sub(r"\b\d{4,}\b", "<NUM>", cleaned)
    cleaned = re.sub(r"0x[0-9a-f]+", "<HEX>", cleaned)
    cleaned = re.sub(r"\b[0-9a-f]{12,}\b", "<HASH>", cleaned)
    return cleaned[:160]


def _scar_fingerprint(
    source: str,
    symptom: str,
    tool: str,
    command_pattern: str,
    globs: Sequence[str],
) -> str:
    payload = {
        "command_pattern": _normalize_command_pattern(command_pattern),
        "globs": sorted({g.replace("\\", "/").strip().lower() for g in globs if g and g.strip()}),
        "source": str(source or "manual").strip().lower(),
        "symptom": _collapse_ws(symptom).lower()[:240],
        "tool": str(tool or "").strip().lower(),
    }
    return _sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _resolve_existing_file(
    raw_ref: str,
    *,
    ops_dir: Path,
    repo_root: Path | None,
) -> Path | None:
    if not raw_ref or raw_ref.lower().startswith("sha256:"):
        return None
    if "\n" in raw_ref or "\r" in raw_ref or len(raw_ref) > 512:
        return None
    candidate = Path(raw_ref)
    search_paths: list[Path] = [candidate]
    if not candidate.is_absolute():
        if repo_root is not None:
            search_paths.append(repo_root / candidate)
        search_paths.append(ops_dir / candidate)
    for path in search_paths:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _extract_file_line(text: str) -> str:
    match = _FILE_LINE_RE.search(text or "")
    if not match:
        return ""
    return match.group(1).replace("\\", "/")


def _extract_exit_code_from_text(text: str) -> int | None:
    match = _EXIT_CODE_TEXT_RE.search(text or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _extract_command_from_text(text: str) -> str:
    match = _CMD_TEXT_RE.search(text or "")
    if match:
        return _collapse_ws(match.group(1))[:200]
    return ""


def _build_command_regex(command: str) -> str:
    tokens = [tok for tok in _collapse_ws(command).split()[:3] if tok]
    if not tokens:
        return ""
    escaped = [re.escape(tok) for tok in tokens]
    return r"\b" + r"\s+".join(escaped)


def _glob_prefix_key(glob_pat: str) -> str:
    norm = str(glob_pat or "").replace("\\", "/").strip().lower()
    if not norm:
        return ""
    for ch in ("*", "?", "["):
        idx = norm.find(ch)
        if idx >= 0:
            prefix = norm[:idx].rstrip("/")
            return prefix + "/" if prefix else "*"
    return norm


def _extract_scar_tokens(scar: Mapping[str, Any]) -> list[str]:
    tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), Mapping) else {}
    parts: list[str] = []
    for sym in tm.get("symbols") or ():
        if isinstance(sym, str) and sym.strip():
            parts.append(sym.strip().lower())
    for tag in scar.get("tags") or ():
        if isinstance(tag, str) and tag.strip():
            parts.append(tag.strip().lower())
    for field_name in ("symptom", "symptom_pattern", "title", "summary"):
        text = str(scar.get(field_name) or "").lower()
        for tok in _TOKEN_SPLIT_RE.split(text):
            if len(tok) >= 3 and tok not in _NON_STOPWORDS and not tok.isdigit():
                parts.append(tok)
    dedup: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if p not in seen:
            seen.add(p)
            dedup.append(p)
    return dedup[:24]


def _normalize_source(raw: Any, default: str = "tool_failure") -> str:
    val = str(raw or "").strip().lower()
    if val in _VALID_SOURCES:
        return val
    if "deopt" in val or "bailout" in val:
        return "deopt_bailout"
    if "ci" in val:
        return "ci_failure"
    if "astra" in val:
        return "astra_catch"
    if "manual" in val:
        return "manual"
    return default


def _normalize_severity(raw: Any, labels: Sequence[str] = ()) -> str:
    val = str(raw or "").strip().upper()
    if val in _VALID_SEVERITIES:
        return val
    for lbl in labels:
        low = lbl.lower()
        if "p0" in low or "critical" in low or "blocker" in low:
            return "P0"
        if "p2" in low or "minor" in low or "low" in low:
            return "P2"
    return "P1"


def _load_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _extract_scar_id(rec: Mapping[str, Any]) -> str:
    return str(rec.get("scar_id") or rec.get("id") or "").strip()


def _is_scar_expired(scar: Mapping[str, Any], now_dt: datetime) -> tuple[bool, str]:
    if scar.get("active") is False:
        return True, "active_false"
    if scar.get("quarantined") is True:
        return True, "quarantined"
    for field_name in ("state", "status", "antibody_state"):
        val = str(scar.get(field_name) or "").strip().lower()
        if val in _INACTIVE_SCAR_STATES:
            return True, f"{field_name}:{val}"
    if isinstance(scar.get("superseded_by"), str) and scar["superseded_by"].strip():
        return True, "superseded"
    if isinstance(scar.get("invalid_at"), str) and scar["invalid_at"].strip():
        return True, "invalid_at"
    raw_waves = scar.get("ttl_waves")
    if raw_waves is not None and _is_exact_int(raw_waves) and raw_waves <= 0:
        return True, "ttl_waves_exhausted"
    raw_exp = scar.get("expires_utc") or scar.get("valid_to")
    if isinstance(raw_exp, str) and raw_exp.strip():
        exp_dt = _parse_iso_utc(raw_exp)
        if exp_dt is not None and exp_dt <= now_dt:
            return True, "ttl_expired"
    return False, ""


def _materialize_existing_graveyard(
    graveyard_path: Path,
    now_dt: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]]:
    """Fold existing graveyard JSONL into (active_scars, expired_scars, newly_expired)."""
    if not graveyard_path.is_file():
        return [], [], []

    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending_events: list[dict[str, Any]] = []
    explicitly_expired_ids: set[str] = set()

    for rec in _load_jsonl_records(graveyard_path):
        event = str(rec.get("event") or "").strip().lower()
        if event in ("expire", "supersede", "quarantine", "hit", "prevented", "harden"):
            pending_events.append(rec)
            continue
        sid = _extract_scar_id(rec)
        if not sid:
            continue
        scar = dict(rec)
        scar["id"] = sid
        scar.setdefault("scar_id", sid)
        scar.setdefault("hit_count", 1)
        scar.setdefault("prevented_count", 0)
        scar.setdefault("override_count", 0)
        scar.setdefault("firing_count", 0)
        if sid not in by_id:
            order.append(sid)
        by_id[sid] = scar
        inline_sup = str(scar.get("supersedes") or "").strip()
        if inline_sup:
            pending_events.append(
                {
                    "event": "supersede",
                    "target_id": inline_sup,
                    "superseded_by": sid,
                    "invalid_at": scar.get("valid_from") or scar.get("created_utc"),
                }
            )

    for ev in pending_events:
        event = str(ev.get("event") or "").strip().lower()
        target_id = str(ev.get("target_id") or ev.get("scar_id") or "").strip()
        target = by_id.get(target_id)
        if target is None:
            continue
        if event == "expire":
            explicitly_expired_ids.add(target_id)
            target["state"] = "expired"
            target["status"] = "expired"
            target["antibody_state"] = "expired"
            target["active"] = False
            vt = str(ev.get("valid_to") or ev.get("expires_utc") or ev.get("created_utc") or "").strip()
            if vt:
                target["valid_to"] = vt
                target["expires_utc"] = vt
        elif event == "supersede":
            explicitly_expired_ids.add(target_id)
            sup_by = str(ev.get("superseded_by") or "").strip()
            if sup_by:
                target["superseded_by"] = sup_by
            inv_at = str(ev.get("invalid_at") or ev.get("created_utc") or "").strip()
            if inv_at:
                target["invalid_at"] = inv_at
                target["valid_to"] = inv_at
            target["state"] = "superseded"
            target["status"] = "superseded"
            target["antibody_state"] = "superseded"
            target["active"] = False
        elif event == "quarantine":
            explicitly_expired_ids.add(target_id)
            target["quarantined"] = True
            target["state"] = "quarantined"
            target["status"] = "quarantined"
            target["antibody_state"] = "expired"
            target["active"] = False
        elif event == "hit":
            target["hit_count"] = int(target.get("hit_count") or 0) + 1
        elif event == "prevented":
            target["prevented_count"] = int(target.get("prevented_count") or 0) + 1
            target["firing_count"] = int(target.get("firing_count") or 0) + 1
            if ev.get("override") is True:
                target["override_count"] = int(target.get("override_count") or 0) + 1
        elif event == "harden":
            target["antibody_state"] = "hardened_by_test"
            target["status"] = "hardened_by_test"

    active: list[dict[str, Any]] = []
    expired: list[dict[str, Any]] = []
    newly_expired: list[tuple[str, str]] = []
    for sid in order:
        scar = by_id[sid]
        is_exp, reason = _is_scar_expired(scar, now_dt)
        if is_exp:
            expired.append(scar)
            if sid not in explicitly_expired_ids and reason in ("ttl_expired", "ttl_waves_exhausted"):
                newly_expired.append((sid, reason))
        else:
            active.append(scar)
    return active, expired, newly_expired


def _ensure_scar_fingerprint(scar: Mapping[str, Any]) -> str:
    existing = str(scar.get("fingerprint") or "").strip().lower()
    if len(existing) == 64 and all(c in "0123456789abcdef" for c in existing):
        return existing
    tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), Mapping) else {}
    tools = _as_str_list(scar.get("tools") or tm.get("tools"))
    globs = _as_str_list(scar.get("globs") or scar.get("owned_globs") or tm.get("file_globs"))
    return _scar_fingerprint(
        source=str(scar.get("source") or "manual"),
        symptom=str(scar.get("symptom") or scar.get("symptom_pattern") or scar.get("title") or ""),
        tool=tools[0] if tools else "",
        command_pattern=str(scar.get("command") or tm.get("command_regex") or ""),
        globs=globs,
    )


def _fetch_gh_closed_bugs_with_diagnostics(
    repo_root: Path | None,
) -> tuple[list[dict[str, Any]], str | None]:
    cmd = [
        "gh",
        "issue",
        "list",
        "--state",
        "closed",
        "--label",
        "type:bug",
        "--json",
        "number,title,body,labels,url,closedAt",
        "--limit",
        "50",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root) if repo_root is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"gh_closed_bugs_error:{type(exc).__name__}:{_truncate(exc, 160)}"
    if proc.returncode != 0:
        stderr_excerpt = _truncate(proc.stderr or proc.stdout or "", 160)
        msg = f"gh_closed_bugs_exit_{proc.returncode}"
        if stderr_excerpt:
            msg = f"{msg}:{stderr_excerpt}"
        return [], msg
    if not proc.stdout.strip():
        return [], None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return [], f"gh_closed_bugs_json_error:{_truncate(exc, 160)}"
    if not isinstance(data, list):
        return [], f"gh_closed_bugs_invalid_payload:{type(data).__name__}"
    return [item for item in data if isinstance(item, dict)], None


def _fetch_gh_closed_bugs(repo_root: Path | None) -> list[dict[str, Any]]:
    issues, _ = _fetch_gh_closed_bugs_with_diagnostics(repo_root)
    return issues


def _collect_friction_candidates(
    ops_dir: Path,
    *,
    repo_root: Path | None,
    friction_sources: Sequence[Path | str] | None,
    bug_issues: Sequence[Mapping[str, Any]] | None,
    fetch_gh_bugs: bool,
    warnings: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    candidates: list[dict[str, Any]] = []
    sources_scanned: list[str] = []

    fc_path = ops_dir / "runtime" / "friction_candidates.jsonl"
    if fc_path.is_file():
        sources_scanned.append(str(fc_path))
        for rec in _load_jsonl_records(fc_path):
            item = dict(rec)
            item.setdefault("_origin", str(fc_path))
            item.setdefault("source", "tool_failure")
            candidates.append(item)

    events_path = ops_dir / "rsi" / "events.jsonl"
    if events_path.is_file():
        sources_scanned.append(str(events_path))
        for rec in _load_jsonl_records(events_path):
            ev_name = str(rec.get("event") or "").strip().lower()
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if ev_name == "smartscript.deopt_bailout":
                item = dict(payload)
                item.setdefault("event_name", ev_name)
                item.setdefault("source", "deopt_bailout")
                item.setdefault(
                    "title",
                    f"Deopt bailout: {payload.get('skill_id') or 'smartscript'} "
                    f"({payload.get('deopt_code') or 'bailout'})",
                )
                item.setdefault(
                    "symptom",
                    str(
                        payload.get("failed_assertion")
                        or payload.get("stderr_excerpt")
                        or payload.get("deopt_code")
                        or ev_name
                    ),
                )
                item.setdefault("tools", ["smartscripts"])
                item.setdefault("_origin", f"{events_path}:{ev_name}")
                candidates.append(item)
            elif any(k in ev_name for k in ("ci_failure", "ci.failure", "tool_failure", "tool.failure", "test.failure", "gate.failure")):
                item = dict(payload)
                item.setdefault("event_name", ev_name)
                item.setdefault("source", "ci_failure" if "ci" in ev_name else "tool_failure")
                item.setdefault("title", str(payload.get("title") or ev_name))
                item.setdefault(
                    "symptom",
                    str(payload.get("symptom") or payload.get("error") or payload.get("stderr_excerpt") or ev_name),
                )
                item.setdefault("_origin", f"{events_path}:{ev_name}")
                candidates.append(item)

    for raw_src in friction_sources or ():
        src_path = Path(raw_src)
        if not src_path.is_file():
            continue
        sources_scanned.append(str(src_path))
        suffix = src_path.suffix.lower()
        if suffix == ".jsonl":
            for rec in _load_jsonl_records(src_path):
                item = dict(rec)
                item.setdefault("_origin", str(src_path))
                item.setdefault("source", "tool_failure")
                candidates.append(item)
        elif suffix == ".json":
            try:
                loaded = json.loads(src_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                loaded = None
            if isinstance(loaded, dict):
                item = dict(loaded)
                item.setdefault("_origin", str(src_path))
                item.setdefault("receipt_path", str(src_path))
                item.setdefault("source", "tool_failure")
                candidates.append(item)
            elif isinstance(loaded, list):
                for rec in loaded:
                    if isinstance(rec, dict):
                        item = dict(rec)
                        item.setdefault("_origin", str(src_path))
                        item.setdefault("receipt_path", str(src_path))
                        item.setdefault("source", "tool_failure")
                        candidates.append(item)
        else:
            try:
                text = src_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), src_path.name)
            candidates.append(
                {
                    "title": f"Log failure: {src_path.name}",
                    "symptom": first_line[:240],
                    "body": text,
                    "source": "ci_failure" if "ci" in src_path.name.lower() else "tool_failure",
                    "receipt_path": str(src_path),
                    "_origin": str(src_path),
                    "_raw_log_path": str(src_path),
                }
            )

    if bug_issues:
        sources_scanned.append("bug_issues")
        for issue in bug_issues:
            if not isinstance(issue, Mapping):
                continue
            item = dict(issue)
            num = item.get("number")
            origin = f"bug_issue#{num}" if num is not None else "bug_issue"
            item.setdefault("_origin", origin)
            item.setdefault("source", "astra_catch")
            candidates.append(item)

    if fetch_gh_bugs:
        gh_issues, gh_warning = _fetch_gh_closed_bugs_with_diagnostics(repo_root)
        sources_scanned.append("gh:closed:type:bug")
        if gh_warning and warnings is not None:
            warnings.append(gh_warning)
        for issue in gh_issues:
            item = dict(issue)
            num = item.get("number")
            item.setdefault("_origin", f"gh_issue#{num}" if num is not None else "gh_issue")
            item.setdefault("source", "astra_catch")
            candidates.append(item)

    return candidates, sources_scanned


def _validate_and_promote_candidate(
    raw: Mapping[str, Any],
    *,
    ops_dir: Path,
    repo_root: Path | None,
    now_dt: datetime,
    ttl_days: int,
    ttl_waves: int,
) -> tuple[HarvestedScar | None, str]:
    """Validate candidate under strict fail-closed NC-RSI-1 rules."""
    source = _normalize_source(raw.get("source"), default="tool_failure")
    labels = _as_str_list(raw.get("labels"))
    text_blob = "\n".join(
        str(raw.get(k) or "")
        for k in ("body", "stderr_excerpt", "failed_assertion", "evidence", "symptom", "title")
        if raw.get(k)
    )

    # 1. Explicit SHA-256 validation (reject immediately if malformed).
    explicit_sha: str | None = None
    for key in ("falsifying_receipt_sha256", "receipt_sha256", "sha256"):
        if key not in raw or raw[key] is None:
            continue
        val = raw[key]
        if not isinstance(val, str):
            return None, f"invalid_sha256:{key}"
        stripped = val.strip()
        if not stripped:
            continue
        normalized = _normalize_sha256(stripped)
        if normalized is None:
            return None, f"invalid_sha256:{key}"
        explicit_sha = normalized
        break

    receipt_ref = str(raw.get("falsifying_receipt") or raw.get("receipt_path") or "").strip()
    if explicit_sha is None and receipt_ref.lower().startswith("sha256:"):
        normalized = _normalize_sha256(receipt_ref)
        if normalized is None:
            return None, "invalid_sha256:falsifying_receipt"
        explicit_sha = normalized

    if explicit_sha is None:
        # Check inline sha256:<value> in free text.
        any_inline = _INLINE_SHA256_ANY_RE.search(text_blob)
        if any_inline:
            valid_inline = _INLINE_SHA256_RE.search(text_blob)
            if valid_inline is None:
                return None, "invalid_sha256:inline_text"
            explicit_sha = f"sha256:{valid_inline.group(1).lower()}"

    # 2. Resolve optional on-disk receipt file (for concrete evidence and/or SHA-256).
    disk_receipt_path: Path | None = None
    disk_receipt_text = ""
    raw_log_path = str(raw.get("_raw_log_path") or "").strip()
    if raw_log_path:
        disk_receipt_path = _resolve_existing_file(raw_log_path, ops_dir=ops_dir, repo_root=repo_root)
    if disk_receipt_path is None and receipt_ref:
        disk_receipt_path = _resolve_existing_file(receipt_ref, ops_dir=ops_dir, repo_root=repo_root)
    if disk_receipt_path is not None:
        try:
            disk_receipt_text = disk_receipt_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            disk_receipt_path = None
            disk_receipt_text = ""

    combined_text = f"{text_blob}\n{disk_receipt_text}" if disk_receipt_text else text_blob

    # 3. Extract concrete failure evidence: file:line OR (command AND non-zero int exit_code).
    file_line = str(raw.get("file_line") or "").strip().replace("\\", "/")
    if file_line and not _FILE_LINE_RE.fullmatch(file_line):
        extracted_fl = _extract_file_line(file_line)
        file_line = extracted_fl
    if not file_line:
        file_line = _extract_file_line(combined_text)

    command = _collapse_ws(
        raw.get("command") or raw.get("command_skeleton") or raw.get("cmd") or ""
    )
    if not command and disk_receipt_text:
        command = _extract_command_from_text(disk_receipt_text)
    if not command and text_blob:
        command = _extract_command_from_text(text_blob)

    raw_ec = raw.get("exit_code")
    exit_code: int | None = None
    if raw_ec is not None:
        if _is_exact_int(raw_ec):
            exit_code = int(raw_ec)
        elif isinstance(raw_ec, bool):
            return None, "invalid_exit_code:bool"
    if exit_code is None and combined_text:
        exit_code = _extract_exit_code_from_text(combined_text)

    has_file_line = bool(file_line)
    has_cmd_nonzero = bool(command) and exit_code is not None and exit_code != 0
    is_deopt = (
        str(raw.get("event_name") or "").lower() == "smartscript.deopt_bailout"
        or source == "deopt_bailout"
    )
    has_deopt_evidence = (
        is_deopt
        and bool(str(raw.get("deopt_code") or "").strip())
        and bool(str(raw.get("failed_assertion") or "").strip())
        and (has_file_line or (exit_code is not None and exit_code != 0))
    )

    has_sha_source = explicit_sha is not None or disk_receipt_path is not None
    if not (has_file_line or has_cmd_nonzero or has_deopt_evidence):
        if command:
            if exit_code is None:
                if not has_sha_source:
                    return None, "missing_exit_code_and_sha256"
                return None, "missing_exit_code"
            if exit_code == 0:
                return None, "zero_exit_code"
        return None, "missing_file_line_and_command"

    # 4. Compute SHA-256 ONLY from an existing verified on-disk receipt file when absent.
    final_sha = explicit_sha
    if final_sha is None:
        if disk_receipt_path is None:
            return None, "missing_receipt_sha256"
        try:
            final_sha = f"sha256:{_sha256_file_hex(disk_receipt_path)}"
        except OSError:
            return None, "unreadable_receipt_file"

    # 5. Construct v2.0 scar fields & deterministic fingerprint.
    title = _truncate(
        raw.get("title")
        or (f"Bug #{raw['number']}" if raw.get("number") is not None else "")
        or raw.get("symptom")
        or command
        or file_line
        or "Verified failure scar",
        120,
    )
    symptom = _truncate(
        raw.get("symptom")
        or raw.get("failed_assertion")
        or raw.get("error")
        or raw.get("title")
        or command
        or file_line,
        240,
    )
    default_advice = (
        f"Avoid repeating failure at {file_line}; verify with targeted test before merging."
        if file_line
        else f"Guard command `{command[:80]}` (exit {exit_code}); add failing-case check."
    )
    antibody_advice = _truncate(
        raw.get("antibody_advice") or raw.get("do_instead") or raw.get("advice") or default_advice,
        _MAX_ADVICE_CHARS,
    )
    do_instead = _truncate(raw.get("do_instead") or antibody_advice, _MAX_ADVICE_CHARS)

    globs = _as_str_list(raw.get("globs") or raw.get("owned_globs") or raw.get("file_globs"))
    if not globs and file_line:
        fl_path = file_line.rsplit(":", 1)[0]
        if fl_path:
            globs = [fl_path]
    tools = [t.lower() for t in _as_str_list(raw.get("tools") or raw.get("tool_name"))]
    tags = sorted({t.lower() for t in _as_str_list(raw.get("tags") or labels) if t})
    if source not in tags:
        tags.append(source)
    if "nc-rsi-1" not in tags:
        tags.append("nc-rsi-1")

    cmd_regex = _build_command_regex(command)
    fingerprint = _scar_fingerprint(
        source=source,
        symptom=symptom,
        tool=tools[0] if tools else "",
        command_pattern=command,
        globs=globs,
    )
    scar_id = f"scar-{fingerprint[:12]}"
    created_utc = _format_utc(now_dt)
    expires_utc = _format_utc(now_dt + timedelta(days=max(1, int(ttl_days))))
    severity = _normalize_severity(raw.get("severity"), labels)
    final_receipt_ref = receipt_ref or (str(disk_receipt_path) if disk_receipt_path else final_sha)

    scar = HarvestedScar(
        schema_version=_GRAVEYARD_SCHEMA_VERSION,
        event="scar",
        id=scar_id,
        scar_id=scar_id,
        fingerprint=fingerprint,
        created_utc=created_utc,
        valid_from=created_utc,
        expires_utc=expires_utc,
        valid_to=expires_utc,
        ttl_days=int(ttl_days),
        ttl_waves=int(ttl_waves),
        invalid_at=None,
        superseded_by=None,
        trust_tier="receipt_verified",
        state="active",
        status="active",
        antibody_state="active",
        active=True,
        severity=severity,
        source=source,
        title=title,
        symptom=symptom,
        symptom_pattern=symptom,
        antibody_advice=antibody_advice,
        do_instead=do_instead,
        falsifying_receipt_sha256=final_sha,
        falsifying_receipt=final_receipt_ref,
        file_line=file_line,
        command=command,
        exit_code=exit_code,
        globs=globs,
        owned_globs=list(globs),
        tags=tags,
        tools=tools,
        trigger_matcher={
            "tools": tools,
            "file_globs": globs,
            "command_regex": cmd_regex,
        },
    )
    return scar, ""


def _scar_utility_key(scar: Mapping[str, Any], now_dt: datetime) -> tuple[int, float, str]:
    sev = str(scar.get("severity") or "P1").upper()
    sev_w = {"P0": 10.0, "P1": 5.0, "P2": 2.0}.get(sev, 5.0)
    prevented = max(0, int(scar.get("prevented_count") or 0))
    hits = max(0, int(scar.get("hit_count") or 0))
    protected = 1 if (sev == "P0" and prevented > 0) else 0
    created_dt = _parse_iso_utc(scar.get("created_utc") or scar.get("valid_from")) or now_dt
    age_days = max(0.0, (now_dt - created_dt).total_seconds() / 86400.0)
    score = (sev_w + 2.0 * prevented + hits) / (1.0 + age_days / 30.0)
    return (protected, score, _extract_scar_id(scar))


def _compile_graveyard_index(
    active_scars: Sequence[Mapping[str, Any]],
    *,
    graveyard_path: Path,
    now_dt: datetime,
) -> dict[str, Any]:
    ordered = sorted(
        active_scars,
        key=lambda s: _scar_utility_key(s, now_dt),
        reverse=True,
    )[:_MAX_ACTIVE_SCARS]

    scars_map: dict[str, dict[str, Any]] = {}
    by_tool: dict[str, list[str]] = {}
    by_glob_prefix: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}
    regex_candidates: list[dict[str, str]] = []

    for scar in ordered:
        sid = _extract_scar_id(scar)
        if not sid:
            continue
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), Mapping) else {}
        cmd_regex = str(tm.get("command_regex") or "").strip()
        advice = _truncate(
            scar.get("antibody_advice")
            or scar.get("do_instead")
            or scar.get("advice")
            or scar.get("symptom")
            or "",
            _MAX_ADVICE_CHARS,
        )
        globs = _as_str_list(scar.get("globs") or scar.get("owned_globs") or tm.get("file_globs"))
        tags = _as_str_list(scar.get("tags"))
        tools = _as_str_list(scar.get("tools") or tm.get("tools"))
        symptom = str(scar.get("symptom") or scar.get("symptom_pattern") or "").strip()
        title = str(scar.get("title") or symptom or sid).strip()

        scars_map[sid] = {
            "id": sid,
            "scar_id": sid,
            "title": title,
            "symptom": symptom,
            "advice": advice,
            "antibody_advice": advice,
            "cmd_regex": cmd_regex,
            "regex": cmd_regex,
            "globs": globs,
            "tags": tags,
            "active": True,
            "state": "active",
            "status": "active",
            "severity": str(scar.get("severity") or "P1").upper(),
            "source": str(scar.get("source") or "manual").lower(),
            "prevented_count": int(scar.get("prevented_count") or 0),
            "hit_count": int(scar.get("hit_count") or 0),
            "expires_utc": str(scar.get("expires_utc") or scar.get("valid_to") or ""),
            "ttl_waves": int(scar.get("ttl_waves") if _is_exact_int(scar.get("ttl_waves")) else DEFAULT_SCAR_TTL_WAVES),
            "trust_tier": str(scar.get("trust_tier") or "receipt_verified"),
            "falsifying_receipt_sha256": str(scar.get("falsifying_receipt_sha256") or ""),
        }
        for tool in tools:
            by_tool.setdefault(tool.lower(), []).append(sid)
        for glob_pat in globs:
            pkey = _glob_prefix_key(glob_pat)
            if pkey:
                by_glob_prefix.setdefault(pkey, []).append(sid)
        for tok in _extract_scar_tokens(scar):
            by_token.setdefault(tok, []).append(sid)
        if cmd_regex:
            regex_candidates.append({"scar_id": sid, "cmd_regex": cmd_regex, "regex": cmd_regex})

    for mapping in (by_tool, by_glob_prefix, by_token):
        for key in list(mapping.keys()):
            mapping[key] = sorted(set(mapping[key]))

    source_sha = _sha256_file_hex(graveyard_path) if graveyard_path.is_file() else ""
    now_iso = _format_utc(now_dt)
    return {
        "schema_version": _GRAVEYARD_SCHEMA_VERSION,
        "updated_utc": now_iso,
        "built_utc": now_iso,
        "source_jsonl_sha256": source_sha,
        "active_count": len(scars_map),
        "max_active_cap": _MAX_ACTIVE_SCARS,
        "scars": scars_map,
        "by_tool": dict(sorted(by_tool.items())),
        "by_glob_prefix": dict(sorted(by_glob_prefix.items())),
        "by_token": dict(sorted(by_token.items())),
        "regex_candidates": regex_candidates,
    }


def harvest_graveyard_antibodies(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    dry_run: bool = True,
    ttl_days: int = DEFAULT_SCAR_TTL_DAYS,
    ttl_waves: int = DEFAULT_SCAR_TTL_WAVES,
    fetch_gh_bugs: bool = False,
) -> GraveyardHarvestReport:
    """Harvest receipt-verified v2.0 graveyard antibodies under fail-closed NC-RSI-1 gating."""
    t0 = time.perf_counter()
    ops_path = Path(ops_dir)
    root_path = Path(repo_root) if repo_root is not None else None
    graveyard_path = ops_path / "graveyard.jsonl"
    index_path = ops_path / "graveyard_scars_index.json"
    now_dt = _utc_now()

    existing_active, existing_expired, newly_expired = _materialize_existing_graveyard(
        graveyard_path, now_dt
    )
    seen_fps: set[str] = {_ensure_scar_fingerprint(s) for s in existing_active}

    warnings: list[str] = []
    candidates, sources_scanned = _collect_friction_candidates(
        ops_path,
        repo_root=root_path,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        fetch_gh_bugs=fetch_gh_bugs,
        warnings=warnings,
    )

    promoted: list[HarvestedScar] = []
    rejected_reasons: list[dict[str, str]] = []
    rejection_counts: Counter[str] = Counter()
    deduplicated = 0

    for raw in candidates:
        scar, reject_reason = _validate_and_promote_candidate(
            raw,
            ops_dir=ops_path,
            repo_root=root_path,
            now_dt=now_dt,
            ttl_days=ttl_days,
            ttl_waves=ttl_waves,
        )
        if scar is None:
            rejection_counts[reject_reason] += 1
            rejected_reasons.append(
                {
                    "origin": str(raw.get("_origin") or "unknown"),
                    "reason": reject_reason,
                }
            )
            continue
        if scar.fingerprint in seen_fps:
            deduplicated += 1
            continue
        seen_fps.add(scar.fingerprint)
        promoted.append(scar)

    final_active: list[dict[str, Any]] = list(existing_active) + [s.to_dict() for s in promoted]

    if not dry_run:
        ops_path.mkdir(parents=True, exist_ok=True)
        lock_path = ops_path / ".graveyard.lock"
        with _cross_process_lock(lock_path):
            # Re-read under lock to avoid losing concurrent updates.
            locked_active, locked_expired, locked_newly_expired = _materialize_existing_graveyard(
                graveyard_path, now_dt
            )
            locked_fps = {_ensure_scar_fingerprint(s) for s in locked_active}
            lines_to_append: list[str] = []
            now_iso = _format_utc(now_dt)
            for exp_id, exp_reason in locked_newly_expired:
                exp_event = {
                    "schema_version": _GRAVEYARD_SCHEMA_VERSION,
                    "event": "expire",
                    "target_id": exp_id,
                    "scar_id": exp_id,
                    "expiry_condition": exp_reason,
                    "valid_to": now_iso,
                    "expires_utc": now_iso,
                    "created_utc": now_iso,
                }
                lines_to_append.append(json.dumps(exp_event, sort_keys=True, separators=(",", ":")))

            merged_active = list(locked_active)
            for scar in promoted:
                if scar.fingerprint in locked_fps:
                    continue
                locked_fps.add(scar.fingerprint)
                scar_dict = scar.to_dict()
                lines_to_append.append(json.dumps(scar_dict, sort_keys=True, separators=(",", ":")))
                merged_active.append(scar_dict)

            if lines_to_append:
                with graveyard_path.open("a", encoding="utf-8", newline="\n") as fh:
                    for line in lines_to_append:
                        fh.write(line + "\n")
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass

            index_payload = _compile_graveyard_index(
                merged_active,
                graveyard_path=graveyard_path,
                now_dt=now_dt,
            )
            _atomic_write_json(index_path, index_payload)
            final_active = merged_active
            existing_expired = locked_expired
            newly_expired = locked_newly_expired

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return GraveyardHarvestReport(
        schema_version=SCHEMA_VERSION,
        dry_run=bool(dry_run),
        ops_dir=str(ops_path),
        sources_scanned=sources_scanned,
        candidates_seen=len(candidates),
        scars_promoted=len(promoted),
        scars_deduplicated=deduplicated,
        scars_rejected_unverified=len(rejected_reasons),
        scars_expired=len(existing_expired),
        active_scars_count=len(final_active),
        graveyard_path=str(graveyard_path),
        index_path=str(index_path),
        promoted_scars=[s.to_dict() for s in promoted],
        rejected_reasons=rejected_reasons,
        rejection_summary=dict(sorted(rejection_counts.items())),
        warnings=warnings,
        elapsed_ms=elapsed_ms,
    )


# ---------------------------------------------------------------------------
# Part 2: Trace-to-SmartScript Compiler (O(N) Fast Streaming)
# ---------------------------------------------------------------------------


def _fast_parse_ts_seconds(ts: str, day_cache: dict[str, int]) -> int:
    """Fast ISO-8601 UTC timestamp parser avoiding datetime.fromisoformat in hot loops."""
    if not ts or len(ts) < 19:
        return -1
    day_key = ts[:10]
    day_base = day_cache.get(day_key)
    if day_base is None:
        try:
            year = int(day_key[0:4])
            month = int(day_key[5:7])
            day = int(day_key[8:10])
            day_base = date(year, month, day).toordinal() * 86400
        except ValueError:
            return -1
        day_cache[day_key] = day_base
    try:
        hour = int(ts[11:13])
        minute = int(ts[14:16])
        second = int(ts[17:19])
    except ValueError:
        return -1
    return day_base + hour * 3600 + minute * 60 + second


def _check_step_safety_text(token: str) -> str:
    """Return rejection reason if a step token violates safety rules, else empty string."""
    low = token.strip().lower()
    if not low:
        return "empty_step"
    base = os.path.basename(low.split(":", 1)[-1].split()[0])
    if base in _TRIVIAL_NOOP_COMMANDS or low in _TRIVIAL_NOOP_COMMANDS:
        return f"trivial_noop:{base}"
    for reason, pat in _FORBIDDEN_STEP_PATTERNS:
        if pat.search(token):
            return reason
    return ""


def _stream_trace_sessions(
    traces_path: Path,
) -> tuple[list[list[str]], list[list[str]], int, int, float, dict[str, set[str]]]:
    """Stream cognitive_traces.jsonl in O(N) into deduplicated session token and skeleton lists."""
    t0 = time.perf_counter()
    if not traces_path.is_file():
        return [], [], 0, 0, 0.0, {}

    loads = json.loads
    day_cache: dict[str, int] = {}
    token_skeletons: dict[str, set[str]] = {}

    explicit_sessions: dict[str, list[str]] = defaultdict(list)
    explicit_session_skels: dict[str, list[str]] = defaultdict(list)
    explicit_last_pre: dict[str, str] = {}
    implicit_sessions: list[list[str]] = []
    implicit_session_skels: list[list[str]] = []
    current_implicit: list[str] = []
    current_implicit_skels: list[str] = []
    current_implicit_ts = -1
    current_implicit_last_pre = ""

    lines_scanned = 0
    corrupt_skipped = 0

    with traces_path.open("rb") as fh:
        for raw_line in fh:
            if not raw_line or raw_line.isspace():
                continue
            lines_scanned += 1
            try:
                rec = loads(raw_line)
            except (ValueError, UnicodeDecodeError):
                corrupt_skipped += 1
                continue
            if type(rec) is not dict:
                corrupt_skipped += 1
                continue

            sig = rec.get("signature")
            token = sig if sig else rec.get("tool_name")
            if not token:
                continue
            if type(token) is not str:
                token = str(token)
            token = token.strip().lower()
            if not token:
                continue

            skel_text = ""
            skel = rec.get("command_skeleton")
            if skel and type(skel) is str:
                skel_text = skel
            else:
                argv = rec.get("argv_template")
                if argv and type(argv) is list:
                    skel_text = " ".join(str(x) for x in argv[:12])

            sset = token_skeletons.get(token)
            if sset is None:
                sset = set()
                token_skeletons[token] = sset
            if skel_text and len(sset) < 64:
                sset.add(skel_text)

            skel_label = skel_text.strip().lower() if skel_text else ""

            ev_type = rec.get("event_type")
            sid = rec.get("session_id") or rec.get("conversation_id")
            if sid:
                if ev_type == "PreToolUse":
                    explicit_last_pre[sid] = token
                    explicit_sessions[sid].append(token)
                    explicit_session_skels[sid].append(skel_label)
                elif ev_type == "PostToolUse":
                    if explicit_last_pre.get(sid) == token:
                        explicit_last_pre[sid] = ""
                        if skel_label and explicit_session_skels[sid] and not explicit_session_skels[sid][-1]:
                            explicit_session_skels[sid][-1] = skel_label
                        continue
                    explicit_sessions[sid].append(token)
                    explicit_session_skels[sid].append(skel_label)
                else:
                    explicit_sessions[sid].append(token)
                    explicit_session_skels[sid].append(skel_label)
            else:
                ts_sec = _fast_parse_ts_seconds(rec.get("ts_utc") or "", day_cache)
                if current_implicit and current_implicit_ts >= 0 and ts_sec >= 0:
                    gap = ts_sec - current_implicit_ts
                    if gap > _SESSION_GAP_SECONDS or gap < -_SESSION_GAP_SECONDS:
                        implicit_sessions.append(current_implicit)
                        implicit_session_skels.append(current_implicit_skels)
                        current_implicit = []
                        current_implicit_skels = []
                        current_implicit_last_pre = ""
                if ts_sec >= 0:
                    current_implicit_ts = ts_sec
                if ev_type == "PreToolUse":
                    current_implicit_last_pre = token
                    current_implicit.append(token)
                    current_implicit_skels.append(skel_label)
                elif ev_type == "PostToolUse":
                    if current_implicit_last_pre == token:
                        current_implicit_last_pre = ""
                        if skel_label and current_implicit_skels and not current_implicit_skels[-1]:
                            current_implicit_skels[-1] = skel_label
                        continue
                    current_implicit.append(token)
                    current_implicit_skels.append(skel_label)
                else:
                    current_implicit.append(token)
                    current_implicit_skels.append(skel_label)

    if current_implicit:
        implicit_sessions.append(current_implicit)
        implicit_session_skels.append(current_implicit_skels)

    sessions = list(explicit_sessions.values()) + implicit_sessions
    session_skels = list(explicit_session_skels.values()) + implicit_session_skels
    scan_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return sessions, session_skels, lines_scanned, corrupt_skipped, scan_ms, token_skeletons


def _validate_script_ast_safety(source: str) -> tuple[bool, str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, f"ast_syntax_error:{exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_AST_IMPORTS:
                    return False, f"forbidden_import:{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in _FORBIDDEN_AST_IMPORTS:
                return False, f"forbidden_import_from:{node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_AST_CALLS:
                return False, f"forbidden_call:{node.func.id}"
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"eval", "exec", "system"}:
                return False, f"forbidden_attr_call:{node.func.attr}"
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return False, "forbidden_shell_true"
    return True, "ok"


def _generate_candidate_script(manifest: SmartScriptManifest, motif: Sequence[str]) -> str:
    """Emit a pure-stdlib, deterministic, LF-normalized SmartScript Python module."""
    manifest_meta = {
        "skill_id": manifest.skill_id,
        "workflow_name": manifest.workflow_name,
        "version": int(manifest.version),
        "schema_version": manifest.schema_version,
        "manifest_schema_version": manifest.manifest_schema_version,
        "compiler_abi": manifest.compiler_abi,
        "provenance": manifest.provenance,
        "verified_run_count": int(manifest.verified_run_count),
        "motif": list(motif),
    }
    input_schema = [s.to_dict() for s in manifest.input_schema]
    preconditions = [c.to_dict() for c in manifest.preconditions]
    steps = [s.to_dict() for s in manifest.steps]
    postconditions = [c.to_dict() for c in manifest.postconditions]

    lines = [
        f'"""Auto-generated SmartScript for workflow {manifest.workflow_name!r} (v{manifest.version}).',
        "",
        "Compiled by fractalpus.consolidation.reflex_harvester.",
        "Pure Python 3.10+ stdlib; deterministic dry-run; zero dynamic code evaluation.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import argparse",
        "import json",
        "import sys",
        "from typing import Any",
        "",
        f"SKILL_ID: str = {manifest.skill_id!r}",
        f"VERSION: int = {int(manifest.version)}",
        f"MANIFEST_META: dict[str, Any] = {pprint.pformat(manifest_meta, sort_dicts=True)}",
        f"INPUT_SCHEMA: list[dict[str, Any]] = {pprint.pformat(input_schema, sort_dicts=True)}",
        f"PRECONDITIONS: list[dict[str, Any]] = {pprint.pformat(preconditions, sort_dicts=True)}",
        f"STEPS: list[dict[str, Any]] = {pprint.pformat(steps, sort_dicts=True)}",
        f"POSTCONDITIONS: list[dict[str, Any]] = {pprint.pformat(postconditions, sort_dicts=True)}",
        "",
        "",
        "def run(inputs: dict[str, Any], *, runtime: Any = None) -> dict[str, Any]:",
        '    """Execute via SmartScriptRuntime or return a deterministic dry-run plan."""',
        "    if runtime is not None:",
        "        receipt = runtime.run(SKILL_ID, inputs, version=VERSION)",
        "        return receipt.to_dict()",
        '    dry_run = bool(inputs.get("dry_run", True))',
        '    repo_root = str(inputs.get("repo_root", "."))',
        "    executed_steps = [",
        "        {",
        '            "step_index": int(step["step_index"]),',
        '            "action": str(step["action"]),',
        '            "step_kind": str(step["step_kind"]),',
        '            "mode": "dry_run" if dry_run else "planned",',
        "        }",
        "        for step in STEPS",
        "    ]",
        "    return {",
        '        "skill_id": SKILL_ID,',
        '        "version": VERSION,',
        '        "status": "ok",',
        '        "dry_run": dry_run,',
        '        "repo_root": repo_root,',
        '        "step_count": len(executed_steps),',
        '        "steps": executed_steps,',
        "    }",
        "",
        "",
        "def _main(argv: list[str] | None = None) -> int:",
        "    parser = argparse.ArgumentParser(prog=SKILL_ID)",
        '    parser.add_argument("--dry-run", action="store_true", default=True)',
        '    parser.add_argument("--json", action="store_true", default=False)',
        '    parser.add_argument("--repo-root", default=".")',
        "    args = parser.parse_args(argv)",
        '    result = run({"dry_run": bool(args.dry_run), "repo_root": args.repo_root})',
        "    if args.json:",
        "        sys.stdout.write(json.dumps(result, sort_keys=True) + '\\n')",
        "    else:",
        "        sys.stdout.write(f\"{result['skill_id']} v{result['version']}: {result['status']}\\n\")",
        "    return 0",
        "",
        "",
        'if __name__ == "__main__":',
        "    raise SystemExit(_main())",
        "",
    ]
    return _normalize_lf("\n".join(lines))


def _verify_candidate_static_safety(
    script_source: str,
    manifest: SmartScriptManifest,
    *,
    allowed_provenances: frozenset[str] | set[str] | tuple[str, ...] = (
        PROVENANCE_LIVE,
        PROVENANCE_SHADOW_DRY_RUN,
        PROVENANCE_DRY_RUN_PREVIEW,
    ),
) -> tuple[bool, str]:
    """Run pure in-memory static safety, AST, LF, and SHA-256 self-consistency checks."""
    if "\r" in script_source:
        return False, "non_lf_line_endings"
    normalized_source = _normalize_lf(script_source)
    if manifest.provenance not in allowed_provenances:
        return False, f"invalid_provenance:{manifest.provenance}"
    if len(manifest.steps) < 2:
        return False, "insufficient_steps"
    if not manifest.preconditions or not manifest.postconditions:
        return False, "missing_pre_or_postconditions"
    for step in manifest.steps:
        ok, reason = validate_step_safety(step)
        if not ok:
            return False, f"unsafe_step:{reason}"
    ast_ok, ast_reason = _validate_script_ast_safety(normalized_source)
    if not ast_ok:
        return False, ast_reason
    actual_script_sha = _sha256_text(normalized_source)
    if not manifest.script_sha256 or manifest.script_sha256 != actual_script_sha:
        return False, "integrity_failed:script_sha256_mismatch"
    expected_manifest_sha = manifest.compute_sha256()
    if not manifest.manifest_sha256 or manifest.manifest_sha256 != expected_manifest_sha:
        return False, "integrity_failed:manifest_sha256_mismatch"
    return True, "ok"


def _verify_candidate_shadow_parity(
    script_source: str,
    manifest: SmartScriptManifest,
) -> tuple[bool, str]:
    """Run static safety, temp-dir integrity, and 2x consecutive dry-run parity checks."""
    normalized_source = _normalize_lf(script_source)
    static_ok, static_reason = _verify_candidate_static_safety(
        normalized_source,
        manifest,
        allowed_provenances=(PROVENANCE_LIVE, PROVENANCE_SHADOW_DRY_RUN),
    )
    if not static_ok:
        return False, static_reason

    with tempfile.TemporaryDirectory(prefix="fractalpus-shadow-") as tmp:
        tmp_dir = Path(tmp)
        script_path = tmp_dir / (manifest.script_filename or "v1_script.py")
        manifest_path = tmp_dir / f"v{manifest.version}.manifest.json"
        script_path.write_bytes(normalized_source.encode("utf-8"))
        manifest_path.write_bytes(
            (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        )
        integrity_ok, integrity_reason = manifest.verify_integrity(script_path)
        if not integrity_ok:
            return False, f"integrity_failed:{integrity_reason}"

        cmd = [sys.executable, "-B", str(script_path), "--dry-run", "--json"]
        outputs: list[str] = []
        for run_idx in range(2):
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=_SHADOW_TIMEOUT_S,
                    shell=False,
                    **windows_silent_subprocess_kwargs(),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, f"shadow_run_{run_idx + 1}_error:{exc}"
            if proc.returncode != 0:
                return False, f"shadow_run_{run_idx + 1}_exit:{proc.returncode}"
            out = proc.stdout.strip()
            if not out:
                return False, f"shadow_run_{run_idx + 1}_empty_stdout"
            try:
                parsed = json.loads(out)
            except json.JSONDecodeError:
                return False, f"shadow_run_{run_idx + 1}_invalid_json"
            if not isinstance(parsed, dict):
                return False, f"shadow_run_{run_idx + 1}_non_object_json"
            outputs.append(out)

        if outputs[0] != outputs[1]:
            return False, "shadow_parity_mismatch"

    return True, "ok"


def _build_manifest_for_workflow(
    *,
    skill_id: str,
    workflow_name: str,
    steps_spec: Sequence[tuple[str, str, dict[str, Any]]],
    motif: Sequence[str],
    occurrences: int,
    now_iso: str,
    provenance: str = PROVENANCE_SHADOW_DRY_RUN,
    verified_run_count: int = 0,
) -> tuple[SmartScriptManifest, str]:
    steps: list[SmartScriptStep] = []
    for idx, (action, step_kind, params) in enumerate(steps_spec):
        steps.append(
            SmartScriptStep(
                step_index=idx,
                step_kind=step_kind,
                modality="cli",
                action=action,
                params=dict(params),
                expected_exit_code=0,
                timeout_s=30.0,
            )
        )
    motif_digest = _sha256_text("|".join(motif))[:12]
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name,
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        compiler_abi="smartscripts.v2",
        input_schema=[
            InputParamSpec(name="repo_root", param_type="str", required=False, default="."),
            InputParamSpec(name="dry_run", param_type="bool", required=False, default=True),
        ],
        preconditions=[
            SkillCondition(
                name="repo_root_non_empty",
                field_path="inputs.repo_root",
                operator="non_empty",
            )
        ],
        steps=steps,
        postconditions=[
            SkillCondition(
                name="status_ok",
                field_path="outputs.status",
                operator="equals",
                expected="ok",
            )
        ],
        source_trajectory_ids=[f"trace-motif-{motif_digest}-n{occurrences}"],
        provenance=provenance,
        verified_run_count=int(verified_run_count),
        enabled=True,
        compiled_at_utc=now_iso,
        script_filename="v1_script.py",
    )
    script_source = _generate_candidate_script(manifest, motif)
    manifest.script_sha256 = _sha256_text(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest, script_source


def _is_safe_cached_label(label: str, cache: dict[str, bool]) -> bool:
    cached = cache.get(label)
    if cached is None:
        cached = not bool(_check_step_safety_text(label))
        cache[label] = cached
    return cached


def _match_single_session_skeletons(
    toks: Sequence[str],
    skels: Sequence[str],
    skel_groups: Sequence[Sequence[str]],
    excludes: Sequence[str],
    skel_safe_cache: dict[str, bool],
) -> tuple[str, ...] | None:
    g0_hit: str | None = None
    g1_hit: str | None = None
    matched_seq: list[str] = []
    has_g1 = len(skel_groups) > 1
    for tok, skel in zip(toks, skels):
        if not skel or (excludes and any(ex in skel for ex in excludes)):
            continue
        in_g0 = any(kw in skel for kw in skel_groups[0])
        in_g1 = has_g1 and any(kw in skel for kw in skel_groups[1])
        if not in_g0 and not in_g1:
            continue
        if not _is_safe_cached_label(tok, skel_safe_cache) or not _is_safe_cached_label(
            skel, skel_safe_cache
        ):
            return None
        if in_g0 and g0_hit is None:
            g0_hit = skel
            matched_seq.append(skel)
            continue
        if in_g1 and (g1_hit is None or skel != g0_hit):
            if g1_hit is None:
                g1_hit = skel
            if skel not in matched_seq:
                matched_seq.append(skel)
            continue
        if len(matched_seq) < _MAX_MOTIF_LEN and skel not in matched_seq:
            matched_seq.append(skel)
    if g0_hit is not None and g1_hit is not None and len(set(matched_seq)) >= 2:
        return tuple(matched_seq[:_MAX_MOTIF_LEN])
    return None


def _match_spec_by_skeletons(
    spec: dict[str, Any],
    sessions: Sequence[Sequence[str]],
    session_skels: Sequence[Sequence[str]],
    min_occurrences: int,
    skel_safe_cache: dict[str, bool],
) -> tuple[tuple[str, ...] | None, int]:
    skel_groups = spec.get("skeleton_groups", ())
    if not (skel_groups and sessions and session_skels):
        return None, 0
    excludes = spec.get("exclude_skeleton_substrings", ())
    sess_count = 0
    sample_motif: tuple[str, ...] | None = None
    for toks, skels in zip(sessions, session_skels):
        seq = _match_single_session_skeletons(
            toks, skels, skel_groups, excludes, skel_safe_cache
        )
        if seq is None:
            continue
        sess_count += 1
        if sample_motif is None:
            sample_motif = seq
    if sess_count >= min_occurrences and sample_motif is not None:
        return sample_motif, sess_count
    return None, 0


def _match_spec_by_motifs(
    spec: dict[str, Any],
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    best_motif: tuple[str, ...] | None,
    best_count: int,
) -> tuple[tuple[str, ...] | None, int]:
    groups = spec["match_groups"]
    keywords = spec.get("keywords", ())
    for motif, count in motif_counts.items():
        if count < min_occurrences or count <= best_count or len(set(motif)) < 2:
            continue
        motif_set = set(motif)
        if not all(bool(motif_set & g) for g in groups):
            continue
        if keywords and not any(kw in tok for kw in keywords for tok in motif):
            continue
        best_count = count
        best_motif = motif
    return best_motif, best_count


def _match_canonical_workflows(
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    *,
    sessions: Sequence[Sequence[str]] = (),
    session_skels: Sequence[Sequence[str]] = (),
) -> list[tuple[dict[str, Any], tuple[str, ...], int]]:
    matched: list[tuple[dict[str, Any], tuple[str, ...], int]] = []
    # Cache safety checks across unique skeleton strings encountered in sessions.
    skel_safe_cache: dict[str, bool] = {}

    for spec in _CANONICAL_WORKFLOWS:
        if str(spec["skill_id"]) in _BUILTIN_FLEET_SKILL_IDS:
            continue
        # 1. Match via command_skeleton + token across sessions so collapsed signatures
        #    like ("run_command:git", "run_command:git") still recognize canonical workflows.
        best_motif, best_count = _match_spec_by_skeletons(
            spec, sessions, session_skels, min_occurrences, skel_safe_cache
        )
        # 2. Fallback/comparison: match on discovered safe token motifs (handles v1.0 traces
        #    with signature-only entries lacking command_skeleton).
        best_motif, best_count = _match_spec_by_motifs(
            spec, motif_counts, min_occurrences, best_motif, best_count
        )
        if best_motif is not None:
            matched.append((spec, best_motif, best_count))
    return matched


def _update_capability_index_preserving_existing(
    smartscripts_dir: Path,
) -> Path:
    index_path = smartscripts_dir / "capability_index.json"
    prior_entries: list[dict[str, Any]] = []
    if index_path.is_file():
        try:
            prior = json.loads(index_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(prior, dict) and isinstance(prior.get("skills"), list):
                prior_entries = [e for e in prior["skills"] if isinstance(e, dict)]
        except (OSError, json.JSONDecodeError):
            prior_entries = []

    rebuilt = update_capability_index(smartscripts_dir)
    current_skills = list(rebuilt.get("skills") or [])
    current_ids = {str(s.get("skill_id") or "") for s in current_skills}

    merged = False
    for entry in prior_entries:
        sid = str(entry.get("skill_id") or "")
        if not sid or sid in current_ids:
            continue
        health = str(entry.get("health_state") or entry.get("status") or "healthy").strip().lower()
        if health in _UNHEALTHY_SCRIPT_STATES:
            continue
        current_skills.append(entry)
        current_ids.add(sid)
        merged = True

    if merged:
        rebuilt["skills"] = sorted(current_skills, key=lambda s: str(s.get("skill_id") or ""))
        _atomic_write_json(index_path, rebuilt)
    return index_path


def compile_traces_to_smartscripts(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    traces_path: Path | str | None = None,
    smartscripts_dir: Path | str | None = None,
    dry_run: bool = True,
    min_occurrences: int = 3,
    max_candidates: int = 8,
) -> TraceCompilerReport:
    """Stream cognitive traces in O(N) and compile 2x-shadow-verified SmartScript packages."""
    del repo_root  # Reserved for caller parity; paths derive strictly from ops_dir/overrides.
    t0 = time.perf_counter()
    ops_path = Path(ops_dir)
    resolved_traces = Path(traces_path) if traces_path is not None else (ops_path / "cognitive_traces.jsonl")
    resolved_smartscripts = (
        Path(smartscripts_dir) if smartscripts_dir is not None else (ops_path / "smartscripts")
    )
    cap_index_path = resolved_smartscripts / "capability_index.json"
    min_occ = max(1, int(min_occurrences))
    max_cand = max(0, int(max_candidates))

    sessions, session_skels, lines_scanned, corrupt_skipped, scan_ms, _token_skeletons = (
        _stream_trace_sessions(resolved_traces)
    )

    # Memoized per-occurrence safety checks (never globally poison tokens from one bad skeleton).
    tok_safety_cache: dict[str, str] = {}
    skel_safety_cache: dict[str, str] = {}

    def _get_step_safety_reason(tok: str, skel: str) -> str:
        t_reason = tok_safety_cache.get(tok)
        if t_reason is None:
            t_reason = _check_step_safety_text(tok)
            tok_safety_cache[tok] = t_reason
        if t_reason:
            return t_reason
        if not skel:
            return ""
        s_reason = skel_safety_cache.get(skel)
        if s_reason is None:
            s_reason = _check_step_safety_text(skel)
            skel_safety_cache[skel] = s_reason
        return s_reason

    # Count recurring multi-step motifs (length 2..5) per session occurrence.
    safe_motif_counts: Counter[tuple[str, ...]] = Counter()
    rejected_samples: list[dict[str, str]] = []
    rejected_by_reason_counter: Counter[str] = Counter()
    seen_rejected_keys: set[str] = set()
    total_rejected_motifs = 0

    for session, skels in zip(sessions, session_skels):
        n = len(session)
        if n < _MIN_MOTIF_LEN:
            continue
        step_reasons = [
            _get_step_safety_reason(tok, skel)
            for tok, skel in zip(session, skels)
        ]
        session_safe_motifs: set[tuple[str, ...]] = set()
        upper = min(_MAX_MOTIF_LEN, n)
        for length in range(_MIN_MOTIF_LEN, upper + 1):
            for start in range(0, n - length + 1):
                motif = tuple(session[start : start + length])
                # Skip trivial single-step repeats like [x, x].
                if len(set(motif)) < 2:
                    continue
                unsafe_reason = ""
                for idx in range(start, start + length):
                    r = step_reasons[idx]
                    if r:
                        unsafe_reason = r
                        break
                if unsafe_reason:
                    total_rejected_motifs += 1
                    rejected_by_reason_counter[unsafe_reason] += 1
                    rkey = f"{unsafe_reason}:{'->'.join(motif)}"
                    if rkey not in seen_rejected_keys and len(rejected_samples) < 50:
                        seen_rejected_keys.add(rkey)
                        rejected_samples.append(
                            {"motif": " -> ".join(motif), "reason": unsafe_reason}
                        )
                    continue
                session_safe_motifs.add(motif)
        for motif in session_safe_motifs:
            safe_motif_counts[motif] += 1

    recurring_motifs = [
        (motif, count)
        for motif, count in safe_motif_counts.items()
        if count >= min_occ
    ]
    recurring_motifs.sort(key=lambda item: (-item[1], -len(item[0]), item[0]))

    # Build candidate specs: canonical matches first, then top general motifs.
    now_iso = _format_utc(_utc_now())
    planned_specs: list[tuple[str, str, list[tuple[str, str, dict[str, Any]]], tuple[str, ...], int, bool]] = []
    used_skill_ids: set[str] = set(_BUILTIN_FLEET_SKILL_IDS)
    covered_motifs: set[tuple[str, ...]] = set()

    for spec, motif, count in _match_canonical_workflows(
        safe_motif_counts,
        min_occ,
        sessions=sessions,
        session_skels=session_skels,
    ):
        if len(planned_specs) >= max_cand:
            break
        sid = str(spec["skill_id"])
        if sid in used_skill_ids:
            continue
        used_skill_ids.add(sid)
        covered_motifs.add(motif)
        steps_spec = [(a, k, dict(p)) for a, k, p in spec["steps"]]
        planned_specs.append((sid, str(spec["workflow_name"]), steps_spec, motif, count, True))

    for motif, count in recurring_motifs:
        if len(planned_specs) >= max_cand:
            break
        if motif in covered_motifs:
            continue
        slug_raw = "-".join(_slugify(t.split(":", 1)[-1], 10) for t in motif[:3])
        slug = _slugify(slug_raw, 28)
        hash6 = _sha256_text("->".join(motif))[:6]
        sid = f"trace-workflow-{slug}-{hash6}"
        if sid in used_skill_ids:
            continue
        used_skill_ids.add(sid)
        covered_motifs.add(motif)
        wf_name = f"Trace Workflow: {' -> '.join(motif[:3])}"
        steps_spec = [
            (f"trace.{_slugify(tok, 24).replace('-', '_')}", "python_callable", {"trace_token": tok})
            for tok in motif
        ]
        planned_specs.append((sid, wf_name, steps_spec, motif, count, False))

    compiled_candidates: list[CompiledSmartScriptCandidate] = []
    compiled_scripts: list[tuple[SmartScriptManifest, str]] = []
    shadow_rejected_count = 0
    shadow_verified_count = 0
    candidate_provenance = PROVENANCE_DRY_RUN_PREVIEW if dry_run else PROVENANCE_SHADOW_DRY_RUN

    for sid, wf_name, steps_spec, motif, count, is_canonical in planned_specs:
        manifest, script_source = _build_manifest_for_workflow(
            skill_id=sid,
            workflow_name=wf_name,
            steps_spec=steps_spec,
            motif=motif,
            occurrences=count,
            now_iso=now_iso,
            provenance=candidate_provenance,
            verified_run_count=0,
        )
        if dry_run:
            ok, check_reason = _verify_candidate_static_safety(
                script_source,
                manifest,
                allowed_provenances=(PROVENANCE_DRY_RUN_PREVIEW,),
            )
            is_shadow_verified = False
        else:
            ok, check_reason = _verify_candidate_shadow_parity(script_source, manifest)
            is_shadow_verified = ok
        if not ok:
            shadow_rejected_count += 1
            rejected_by_reason_counter[check_reason] += 1
            if len(rejected_samples) < 50:
                rejected_samples.append({"skill_id": sid, "reason": check_reason})
            continue
        if is_shadow_verified:
            shadow_verified_count += 1
        candidate = CompiledSmartScriptCandidate(
            skill_id=sid,
            workflow_name=wf_name,
            version=manifest.version,
            provenance=manifest.provenance,
            step_count=len(manifest.steps),
            occurrences=count,
            motif=list(motif),
            script_sha256=manifest.script_sha256,
            manifest_sha256=manifest.manifest_sha256,
            shadow_verified=is_shadow_verified,
            canonical=is_canonical,
            skill_dir=str(resolved_smartscripts / sid),
            manifest=manifest.to_dict(),
        )
        compiled_candidates.append(candidate)
        compiled_scripts.append((manifest, script_source))

    candidates_rejected = total_rejected_motifs + shadow_rejected_count
    rejected_reasons = list(rejected_samples[:50])

    skills_written: list[str] = []
    if not dry_run and compiled_scripts:
        resolved_smartscripts.mkdir(parents=True, exist_ok=True)
        for manifest, script_source in compiled_scripts:
            sdir = resolved_smartscripts / manifest.skill_id
            sdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text_lf(sdir / manifest.script_filename, script_source)
            _atomic_write_json(sdir / f"v{manifest.version}.manifest.json", manifest.to_dict())
            _atomic_write_json(
                sdir / "active.json",
                {
                    "skill_id": manifest.skill_id,
                    "active_version": int(manifest.version),
                    "versions": [int(manifest.version)],
                    "history": [
                        {
                            "version": int(manifest.version),
                            "parent_version": None,
                            "reason": "reflex_harvester_shadow_verified",
                            "timestamp_utc": now_iso,
                        }
                    ],
                },
            )
            _atomic_write_json(
                sdir / "health.json",
                {
                    "skill_id": manifest.skill_id,
                    "health_state": "healthy",
                    "consecutive_failures": 0,
                    "verified_run_count": 0,
                    "shadow_parity_runs": 2,
                    "shadow_parity_verified": True,
                    "provenance": manifest.provenance,
                    "updated_utc": now_iso,
                },
            )
            skills_written.append(manifest.skill_id)
        _update_capability_index_preserving_existing(resolved_smartscripts)

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return TraceCompilerReport(
        schema_version=SCHEMA_VERSION,
        dry_run=bool(dry_run),
        traces_path=str(resolved_traces),
        smartscripts_dir=str(resolved_smartscripts),
        lines_scanned=lines_scanned,
        corrupt_lines_skipped=corrupt_skipped,
        sessions_segmented=len(sessions),
        motifs_discovered=len(recurring_motifs),
        candidates_compiled=len(compiled_candidates),
        candidates_shadow_verified=shadow_verified_count,
        candidates_rejected=candidates_rejected,
        skills_written=skills_written,
        scan_elapsed_ms=scan_ms,
        total_elapsed_ms=total_ms,
        candidates=[c.to_dict() for c in compiled_candidates],
        rejected_reasons=rejected_reasons,
        rejected_samples=rejected_samples[:50],
        rejected_by_reason=dict(sorted(rejected_by_reason_counter.items())),
        capability_index_path=str(cap_index_path),
    )


# ---------------------------------------------------------------------------
# Part 3: Combined Entry Point
# ---------------------------------------------------------------------------


def run_reflex_harvest(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    fetch_gh_bugs: bool = False,
) -> dict[str, Any]:
    """Run both graveyard antibody harvesting and trace-to-SmartScript compilation."""
    t0 = time.perf_counter()
    graveyard_report = harvest_graveyard_antibodies(
        ops_dir,
        repo_root=repo_root,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        dry_run=dry_run,
        fetch_gh_bugs=fetch_gh_bugs,
    )
    smartscript_report = compile_traces_to_smartscripts(
        ops_dir,
        repo_root=repo_root,
        dry_run=dry_run,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "schema_version": SCHEMA_VERSION,
        "dry_run": bool(dry_run),
        "graveyard": graveyard_report.to_dict(),
        "smartscripts": smartscript_report.to_dict(),
        "elapsed_ms": elapsed_ms,
    }
