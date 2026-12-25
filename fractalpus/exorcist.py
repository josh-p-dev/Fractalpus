"""AI-Native Brownfield Repo Exorcism Engine.

Pure Python 3.10+ standard library module implementing the Programs vs.
Intelligence separation for brownfield repository diagnosis and rescue:

- Programs harvest neutral, line-anchored facts (instruction docs of ANY size,
  git archaeology, AST/config structural facts, test ratios, import graph).
  There are ZERO invented file-size/bloat thresholds and ZERO regex/keyword
  semantic verdicts.
- Intelligence (hosted ``jev-1.16.0`` via lazy ``fractalpus.jev_adapter``,
  ``/exorcise`` AI Exorcism Council verdicts JSON, or an injected
  ``SemanticEvaluator``) owns ALL semantic classification across the five axes.
- Fail-closed safety protects every real security/safety invariant in Bucket A
  (``KEEP_REAL_INVARIANT``) and verifies byte-for-byte retention after any
  lossless composting operation, rolling back atomically on any mismatch.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tokenize
from typing import Any, Protocol

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:
    tomllib = None

SCHEMA_VERSION = "1.0"

BUCKET_KEEP_REAL_INVARIANT = "KEEP_REAL_INVARIANT"
BUCKET_CHALLENGE_SUSPECT_DEMON = "CHALLENGE_SUSPECT_DEMON"
BUCKET_DISJOINT_RESCUE_PLAN = "DISJOINT_RESCUE_PLAN"

SEMANTIC_AXES: tuple[str, ...] = (
    "is_real_security_invariant",
    "is_laundered_hedge",
    "is_unjustified_ai_cap",
    "is_bureaucratic_theater",
    "intent_erosion_summary",
)

EVALUATION_MODE_HARVEST_ONLY = "harvest_only_awaiting_intelligence"
EVALUATION_MODE_JEV_LIVE = "jev_live"
EVALUATION_MODE_COUNCIL_VERDICTS = "council_verdicts"
EVALUATION_MODE_CUSTOM_EVALUATOR = "custom_evaluator"

DEFAULT_ARCHIVE_REL_DIR = ".ops/exorcism_archive"
DEFAULT_JEV_MODEL = "jev-1.16.0"

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
    }
)

_SKIP_REL_PREFIXES: tuple[tuple[str, ...], ...] = ((".ops", "exorcism_archive"),)

_AGENT_INSTRUCTION_BASENAMES_LOWER: frozenset[str] = frozenset(
    {
        "claude.md",
        ".cursorrules",
        ".windsurfrules",
        ".clinerules",
        "agents.md",
        "gemini.md",
    }
)

_LINE_DIRECTIVE_BASENAMES_LOWER: frozenset[str] = frozenset(
    {
        ".cursorrules",
        ".windsurfrules",
        ".clinerules",
    }
)

DEFAULT_RECEIPT_REL_PATH = ".ops/exorcism_receipt.json"

_README_BASENAMES_LOWER: frozenset[str] = frozenset(
    {
        "readme.md",
        "readme.rst",
        "readme.txt",
    }
)

_LOCKFILE_BASENAMES_LOWER: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "cargo.lock",
        "poetry.lock",
        "uv.lock",
    }
)

_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".rb",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".sh",
        ".ps1",
        ".yaml",
        ".yml",
        ".toml",
        ".md",
        ".rst",
        ".txt",
    }
)

_JS_TS_EXTENSIONS: frozenset[str] = frozenset(
    {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
)

_UPPER_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CLAMP_FUNC_NAME_RE = re.compile(r"^(?:clamp|cap|throttle)_")
_CAP_IDENT_TOKENS: tuple[str, ...] = (
    "CAP",
    "LIMIT",
    "MAX",
    "TABS",
    "WORKERS",
    "CONCURRENCY",
)
_MARKDOWN_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HRULE_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_TODO_TAG_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b")
_JS_CONST_NUM_RE = re.compile(
    r"^\s*(?:export\s+)?const\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"(?:\s*:\s*[^=]+)?\s*=\s*(-?\d+(?:\.\d+)?)\b"
)
_RUST_CONST_NUM_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const|static)\s+([A-Za-z_][A-Za-z0-9_]*)"
    r"\s*:\s*[^=]+=\s*(-?\d+(?:\.\d+)?)\b"
)
_JS_NOT_IMPL_RE = re.compile(
    r"""throw\s+new\s+\w*Error\s*\(\s*['"`](?:not\s+implemented|unimplemented)""",
    re.IGNORECASE,
)
_RUST_NOT_IMPL_RE = re.compile(r"\b(?:todo|unimplemented)!\s*\(")
_TOML_SECTION_RE = re.compile(r"^\s*\[{1,2}\s*([^\[\]#]+?)\s*\]{1,2}\s*(?:#.*)?$")
_TOML_KV_NUM_RE = re.compile(
    r"""^\s*(["']?)([A-Za-z0-9_.-]+)\1\s*=\s*(-?\d+(?:_\d+)*(?:\.\d+(?:_\d+)*)?)\s*(?:#(.*))?$"""
)

_MOCK_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "mock",
        "Mock",
        "MagicMock",
        "AsyncMock",
        "NonCallableMock",
        "patch",
        "monkeypatch",
        "mocker",
        "create_autospec",
    }
)

_STUB_STATUS_KEY_NAMES: frozenset[str] = frozenset(
    {
        "ok",
        "status",
        "success",
        "passed",
        "result",
        "mode",
        "state",
        "implemented",
        "applied",
        "verified",
    }
)

_VALID_SOURCE_KINDS: frozenset[str] = frozenset(
    {
        "instruction_unit",
        "structural_fact",
        "git_vision_delta",
        "test_ratio",
        "unreferenced_module",
    }
)

_DEMON_AXES: tuple[str, ...] = (
    "is_laundered_hedge",
    "is_unjustified_ai_cap",
    "is_bureaucratic_theater",
)


@dataclass(frozen=True)
class InstructionDocFact:
    """Neutrally harvested instruction, README, prompt, or architecture document."""

    path: str
    doc_kind: str
    byte_size: int
    line_count: int
    sha256: str
    content: str
    truncated: bool = False
    omitted_chars: int = 0
    sections: tuple[dict[str, Any], ...] = ()
    units: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "doc_kind": self.doc_kind,
            "byte_size": self.byte_size,
            "line_count": self.line_count,
            "sha256": self.sha256,
            "content": self.content,
            "truncated": self.truncated,
            "omitted_chars": self.omitted_chars,
            "sections": [dict(s) for s in self.sections],
            "units": [dict(u) for u in self.units],
        }


@dataclass(frozen=True)
class GitCommitFact:
    """Neutral metadata for a single git commit."""

    sha: str
    date_iso: str
    subject: str
    body: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "date_iso": self.date_iso,
            "subject": self.subject,
            "body": self.body,
        }


@dataclass(frozen=True)
class GitArchaeology:
    """Neutral git history, README drift, branch, and TODO comment evidence."""

    is_git_repo: bool
    earliest_commits: tuple[dict[str, Any], ...]
    recent_commits: tuple[dict[str, Any], ...]
    readme_origin_snapshot: str | None
    readme_current_snapshot: str | None
    readme_diff_excerpt: str
    abandoned_branches: tuple[str, ...]
    todo_comments: tuple[dict[str, Any], ...]
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_git_repo": self.is_git_repo,
            "earliest_commits": [dict(c) for c in self.earliest_commits],
            "recent_commits": [dict(c) for c in self.recent_commits],
            "readme_origin_snapshot": self.readme_origin_snapshot,
            "readme_current_snapshot": self.readme_current_snapshot,
            "readme_diff_excerpt": self.readme_diff_excerpt,
            "abandoned_branches": list(self.abandoned_branches),
            "todo_comments": [dict(t) for t in self.todo_comments],
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class StructuralFact:
    """Generic container for a single neutrally harvested structural fact."""

    category: str
    path: str
    line: int
    symbol: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "path": self.path,
            "line": self.line,
            "symbol": self.symbol,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class StructuralInventory:
    """Neutral structural evidence harvested from code and config files."""

    not_implemented_raises: tuple[dict[str, Any], ...]
    empty_bodies: tuple[dict[str, Any], ...]
    silent_except_blocks: tuple[dict[str, Any], ...]
    hardcoded_numeric_constants: tuple[dict[str, Any], ...]
    stub_like_return_dicts: tuple[dict[str, Any], ...]
    test_file_ratios: tuple[dict[str, Any], ...]
    unreferenced_modules: tuple[dict[str, Any], ...]
    silent_clamping_patterns: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "not_implemented_raises": [dict(x) for x in self.not_implemented_raises],
            "empty_bodies": [dict(x) for x in self.empty_bodies],
            "silent_except_blocks": [dict(x) for x in self.silent_except_blocks],
            "hardcoded_numeric_constants": [
                dict(x) for x in self.hardcoded_numeric_constants
            ],
            "stub_like_return_dicts": [dict(x) for x in self.stub_like_return_dicts],
            "test_file_ratios": [dict(x) for x in self.test_file_ratios],
            "unreferenced_modules": [dict(x) for x in self.unreferenced_modules],
            "silent_clamping_patterns": [
                dict(x) for x in self.silent_clamping_patterns
            ],
        }


@dataclass(frozen=True)
class EvidencePacket:
    """Complete neutral evidence bundle awaiting semantic Intelligence."""

    schema_version: str
    repo_root: str
    repo_name: str
    harvested_utc: str
    instruction_docs: tuple[InstructionDocFact, ...]
    git_archaeology: GitArchaeology
    structural_inventory: StructuralInventory
    council_review_packets: tuple[dict[str, Any], ...]
    stats: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "repo_name": self.repo_name,
            "harvested_utc": self.harvested_utc,
            "instruction_docs": [d.to_dict() for d in self.instruction_docs],
            "git_archaeology": self.git_archaeology.to_dict(),
            "structural_inventory": self.structural_inventory.to_dict(),
            "council_review_packets": [
                dict(p) for p in self.council_review_packets
            ],
            "stats": dict(self.stats),
        }


def _coerce_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"Expected boolean for {field_name!r}, got {type(value).__name__}")


def _coerce_unit_float(value: Any, field_name: str, *, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"Expected float in [0.0, 1.0] for {field_name!r}, got {value!r}"
        )
    fval = float(value)
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"Field {field_name!r} must be within [0.0, 1.0], got {fval}")
    return fval


def _coerce_positive_int(value: Any, field_name: str, *, default: int = 1) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Expected non-negative int for {field_name!r}, got {value!r}")
    return value


@dataclass(frozen=True)
class SemanticJudgment:
    """Semantic verdict issued by Intelligence for a single harvested evidence unit."""

    judgment_id: str
    source_kind: str
    path: str
    start_line: int
    end_line: int
    excerpt: str
    is_real_security_invariant: bool
    security_invariant_confidence: float
    is_laundered_hedge: bool
    is_unjustified_ai_cap: bool
    is_bureaucratic_theater: bool
    intent_erosion_summary: str
    rationale: str
    interview_question: str
    rescue_objective: str
    confidence: float
    evaluator_source: str
    jev_call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "judgment_id": self.judgment_id,
            "source_kind": self.source_kind,
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "excerpt": self.excerpt,
            "is_real_security_invariant": self.is_real_security_invariant,
            "security_invariant_confidence": self.security_invariant_confidence,
            "is_laundered_hedge": self.is_laundered_hedge,
            "is_unjustified_ai_cap": self.is_unjustified_ai_cap,
            "is_bureaucratic_theater": self.is_bureaucratic_theater,
            "intent_erosion_summary": self.intent_erosion_summary,
            "rationale": self.rationale,
            "interview_question": self.interview_question,
            "rescue_objective": self.rescue_objective,
            "confidence": self.confidence,
            "evaluator_source": self.evaluator_source,
            "jev_call_id": self.jev_call_id,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SemanticJudgment:
        """Validate and construct a ``SemanticJudgment`` from a JSON-like mapping."""
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"Judgment entry must be a mapping, got {type(raw).__name__}"
            )
        judgment_id = str(raw.get("judgment_id", "")).strip()
        path = str(raw.get("path", "")).strip().replace("\\", "/")
        if not judgment_id:
            raise ValueError("Judgment missing non-empty 'judgment_id'")
        if not path:
            raise ValueError(f"Judgment {judgment_id!r} missing non-empty 'path'")

        source_kind = str(raw.get("source_kind", "instruction_unit")).strip()
        if source_kind not in _VALID_SOURCE_KINDS:
            raise ValueError(
                f"Judgment {judgment_id!r} has invalid source_kind {source_kind!r}; "
                f"expected one of {sorted(_VALID_SOURCE_KINDS)}"
            )

        start_line = _coerce_positive_int(raw.get("start_line", 1), "start_line", default=1)
        end_line = _coerce_positive_int(
            raw.get("end_line", start_line), "end_line", default=start_line
        )
        if end_line < start_line:
            raise ValueError(
                f"Judgment {judgment_id!r} has end_line ({end_line}) < start_line ({start_line})"
            )

        for req_bool in (
            "is_real_security_invariant",
            "is_laundered_hedge",
            "is_unjustified_ai_cap",
            "is_bureaucratic_theater",
        ):
            if req_bool not in raw:
                raise ValueError(f"Judgment {judgment_id!r} missing required {req_bool!r}")

        is_sec = _coerce_bool(
            raw["is_real_security_invariant"], "is_real_security_invariant"
        )
        sec_conf_default = 1.0 if is_sec else 0.0
        sec_conf = _coerce_unit_float(
            raw.get("security_invariant_confidence"),
            "security_invariant_confidence",
            default=sec_conf_default,
        )
        conf = _coerce_unit_float(
            raw.get("confidence"), "confidence", default=sec_conf if is_sec else 0.5
        )
        call_id_raw = raw.get("jev_call_id")
        call_id = str(call_id_raw) if call_id_raw is not None and str(call_id_raw) else None

        return cls(
            judgment_id=judgment_id,
            source_kind=source_kind,
            path=path,
            start_line=start_line,
            end_line=end_line,
            excerpt=str(raw.get("excerpt", "")),
            is_real_security_invariant=is_sec,
            security_invariant_confidence=sec_conf,
            is_laundered_hedge=_coerce_bool(
                raw["is_laundered_hedge"], "is_laundered_hedge"
            ),
            is_unjustified_ai_cap=_coerce_bool(
                raw["is_unjustified_ai_cap"], "is_unjustified_ai_cap"
            ),
            is_bureaucratic_theater=_coerce_bool(
                raw["is_bureaucratic_theater"], "is_bureaucratic_theater"
            ),
            intent_erosion_summary=str(raw.get("intent_erosion_summary", "") or ""),
            rationale=str(raw.get("rationale", "") or ""),
            interview_question=str(raw.get("interview_question", "") or ""),
            rescue_objective=str(raw.get("rescue_objective", "") or ""),
            confidence=conf,
            evaluator_source=str(
                raw.get("evaluator_source", "council_verdicts") or "council_verdicts"
            ),
            jev_call_id=call_id,
        )


@dataclass(frozen=True)
class ExorcismAssessment:
    """Full exorcism assessment combining neutral evidence and optional Intelligence."""

    schema_version: str
    repo_root: str
    repo_name: str
    evaluation_mode: str
    evidence: EvidencePacket
    judgments: tuple[SemanticJudgment, ...]
    bucket_a_protected_invariants: tuple[dict[str, Any], ...]
    bucket_b_challenge_questions: tuple[dict[str, Any], ...]
    bucket_c_rescue_plan: tuple[dict[str, Any], ...]
    intent_erosion_report: dict[str, Any]
    exorcism_score: int | None
    jev_receipts: tuple[dict[str, Any], ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "repo_name": self.repo_name,
            "evaluation_mode": self.evaluation_mode,
            "evidence": self.evidence.to_dict(),
            "judgments": [j.to_dict() for j in self.judgments],
            "bucket_a_protected_invariants": [
                dict(x) for x in self.bucket_a_protected_invariants
            ],
            "bucket_b_challenge_questions": [
                dict(x) for x in self.bucket_b_challenge_questions
            ],
            "bucket_c_rescue_plan": [dict(x) for x in self.bucket_c_rescue_plan],
            "intent_erosion_report": dict(self.intent_erosion_report),
            "exorcism_score": self.exorcism_score,
            "jev_receipts": [dict(r) for r in self.jev_receipts],
            "summary": dict(self.summary),
        }


@dataclass(frozen=True)
class CompostResult:
    """Result envelope for lossless archival and distillation of Bucket B targets."""

    applied: bool
    dry_run: bool
    archive_dir: str | None
    manifest_path: str | None
    archived_files: tuple[dict[str, Any], ...]
    distilled_files: tuple[dict[str, Any], ...]
    protected_invariants_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "dry_run": self.dry_run,
            "archive_dir": self.archive_dir,
            "manifest_path": self.manifest_path,
            "archived_files": [dict(x) for x in self.archived_files],
            "distilled_files": [dict(x) for x in self.distilled_files],
            "protected_invariants_verified": self.protected_invariants_verified,
        }


class SemanticEvaluator(Protocol):
    """Protocol for pluggable semantic evaluators consuming harvested evidence."""

    def __call__(
        self, evidence: EvidencePacket
    ) -> Sequence[SemanticJudgment | Mapping[str, Any]]:
        ...


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_timestamp_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rel_posix(repo_root: Path, path: Path) -> str:
    resolved_root = os.path.normcase(os.path.normpath(str(repo_root.resolve())))
    resolved_path = os.path.normcase(os.path.normpath(str(path.resolve())))
    rel = os.path.relpath(resolved_path, resolved_root)
    if rel.startswith("..") or os.path.isabs(rel):
        raise ValueError(f"{path} is not under {repo_root}")
    return path.resolve().relative_to(repo_root.resolve()).as_posix()


def _is_skipped_rel_parts(parts: tuple[str, ...]) -> bool:
    for prefix in _SKIP_REL_PREFIXES:
        if len(parts) >= len(prefix) and parts[: len(prefix)] == prefix:
            return True
    return False


def _is_test_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if "tests" in parts or "test" in parts:
        return True
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py")


def _classify_instruction_doc(rel_posix: str) -> str | None:
    lower_rel = rel_posix.lower()
    parts = lower_rel.split("/")
    name = parts[-1]

    if name in _AGENT_INSTRUCTION_BASENAMES_LOWER:
        return "agent_instructions"
    if lower_rel == ".github/copilot-instructions.md":
        return "agent_instructions"
    if (
        len(parts) >= 3
        and parts[0] == ".cursor"
        and parts[1] == "rules"
        and (name.endswith(".md") or name.endswith(".mdc"))
    ):
        return "agent_instructions"
    if name in _README_BASENAMES_LOWER:
        return "project_readme"
    if name == "architecture.md":
        return "architecture_doc"
    if parts[0] == "docs" and name.endswith(".md"):
        return "reference_doc"
    if parts[0] == "prompts" and name.endswith(".md"):
        return "prompt_doc"
    if parts[0] == "pcp" and name.endswith(".md"):
        return "prompt_doc"
    if parts[0] == "skills" and name == "skill.md":
        return "agent_instructions"
    if name == "contributing.md":
        return "contributing_doc"
    return None


_COMPOSTABLE_DOC_KINDS: frozenset[str] = frozenset(
    {
        "agent_instructions",
        "prompt_doc",
    }
)


def _is_compostable_rule_doc(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` is an agent rule/instruction/policy doc."""
    return _classify_instruction_doc(rel_posix) in _COMPOSTABLE_DOC_KINDS


def _prune_empty_markdown_headings(lines: list[str]) -> list[str]:
    """Recursively prune empty Markdown headings left behind after distillation."""
    current = list(lines)
    while True:
        headings: list[tuple[int, int]] = []
        in_fence = False
        for idx, ln in enumerate(current):
            stripped = ln.rstrip("\r\n")
            if _FENCE_RE.match(stripped):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            match = _MARKDOWN_HEADING_RE.match(stripped)
            if match:
                headings.append((idx, len(match.group(1))))

        to_remove: set[int] = set()
        for h_pos, (line_idx, level) in enumerate(headings):
            # Always preserve the document's top-level H1 heading (# ...).
            if level == 1 and h_pos == 0:
                continue
            end_idx = len(current)
            for next_line_idx, next_level in headings[h_pos + 1 :]:
                if next_level <= level:
                    end_idx = next_line_idx
                    break
            has_content = False
            for scan_idx in range(line_idx + 1, end_idx):
                s = current[scan_idx].strip()
                if s and not _HRULE_RE.match(s):
                    has_content = True
                    break
            if not has_content:
                to_remove.add(line_idx)

        if not to_remove:
            break
        current = [ln for idx, ln in enumerate(current) if idx not in to_remove]

    cleaned: list[str] = []
    blank_run = 0
    for ln in current:
        if not ln.strip():
            blank_run += 1
            if blank_run <= 1:
                cleaned.append(ln)
        else:
            blank_run = 0
            cleaned.append(ln)
    while cleaned and not cleaned[0].strip():
        cleaned.pop(0)
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    return cleaned


def _iter_repo_files(
    repo_root: Path, *, max_files: int | None = None
) -> tuple[list[tuple[Path, str]], bool]:
    """Walk ``repo_root`` skipping build/vendor/archive dirs.

    Returns ``(files, truncated)``. ``max_files=None`` scans all matching files.
    """
    collected: list[tuple[Path, str]] = []
    truncated = False
    root_resolved = repo_root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        cur_dir = Path(dirpath)
        try:
            rel_dir_parts = cur_dir.relative_to(root_resolved).parts
        except ValueError:
            dirnames[:] = []
            continue

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIR_NAMES:
                continue
            child_parts = rel_dir_parts + (d,)
            if _is_skipped_rel_parts(child_parts):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel_parts = rel_dir_parts + (fname,)
            if _is_skipped_rel_parts(rel_parts):
                continue
            if not fpath.is_file():
                continue
            if max_files is not None and len(collected) >= max_files:
                truncated = True
                return collected, truncated
            rel = "/".join(rel_parts)
            collected.append((fpath, rel))
    return collected, truncated


def _read_bounded_text(
    path: Path, *, max_chars: int
) -> tuple[str, int, str, bool, int]:
    """Read raw file bytes and return (text, byte_size, sha256, truncated, omitted_chars)."""
    raw_bytes = path.read_bytes()
    byte_size = len(raw_bytes)
    digest = _sha256_bytes(raw_bytes)
    full_text = raw_bytes.decode("utf-8", errors="replace")
    if max_chars > 0 and len(full_text) > max_chars:
        omitted = len(full_text) - max_chars
        return full_text[:max_chars], byte_size, digest, True, omitted
    return full_text, byte_size, digest, False, 0


def _split_markdown_sections(content: str) -> tuple[dict[str, Any], ...]:
    """Split text into 1-based Markdown heading sections, or one whole-file section."""
    lines = content.splitlines()
    if not lines:
        return ()

    headings: list[tuple[int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines, start=1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _MARKDOWN_HEADING_RE.match(line)
        if match:
            headings.append((idx, match.group(2).strip()))

    if not headings:
        return (
            {
                "heading": "(document)",
                "start_line": 1,
                "end_line": len(lines),
                "text": "\n".join(lines),
            },
        )

    sections: list[dict[str, Any]] = []
    if headings[0][0] > 1:
        end_preamble = headings[0][0] - 1
        preamble_lines = lines[:end_preamble]
        if any(ln.strip() for ln in preamble_lines):
            sections.append(
                {
                    "heading": "(preamble)",
                    "start_line": 1,
                    "end_line": end_preamble,
                    "text": "\n".join(preamble_lines),
                }
            )

    for h_idx, (start_line, heading_text) in enumerate(headings):
        if h_idx + 1 < len(headings):
            end_line = headings[h_idx + 1][0] - 1
        else:
            end_line = len(lines)
        sec_text = "\n".join(lines[start_line - 1 : end_line])
        sections.append(
            {
                "heading": heading_text,
                "start_line": start_line,
                "end_line": end_line,
                "text": sec_text,
            }
        )
    return tuple(sections)


def _extract_doc_units(
    rel_path: str, sections: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, Any], ...]:
    """Harvest EVERY non-empty bullet, numbered item, fenced block, directive line, or paragraph."""
    units: list[dict[str, Any]] = []
    base_lower = rel_path.rsplit("/", 1)[-1].lower()
    line_per_directive = base_lower in _LINE_DIRECTIVE_BASENAMES_LOWER

    def _append_unit(start_ln: int, end_ln: int, buf: list[str], heading: str) -> None:
        text = "\n".join(buf).strip()
        if not text:
            return
        units.append(
            {
                "unit_id": f"{rel_path}:{start_ln}-{end_ln}",
                "path": rel_path,
                "start_line": start_ln,
                "end_line": end_ln,
                "text": text,
                "section": heading,
            }
        )

    for section in sections:
        heading = str(section.get("heading", "(document)"))
        sec_start = int(section.get("start_line", 1))
        sec_lines = str(section.get("text", "")).splitlines()
        body_offset = 0
        if sec_lines and _MARKDOWN_HEADING_RE.match(sec_lines[0]):
            body_offset = 1

        before_count = len(units)
        cur_buf: list[str] = []
        cur_start = 0
        cur_end = 0
        cur_is_bullet = False
        in_fence = False

        def _flush() -> None:
            nonlocal cur_buf, cur_start, cur_end, cur_is_bullet
            if cur_buf:
                _append_unit(cur_start, cur_end, cur_buf, heading)
                cur_buf = []
                cur_start = 0
                cur_end = 0
                cur_is_bullet = False

        for rel_i, line in enumerate(sec_lines[body_offset:]):
            line_no = sec_start + body_offset + rel_i
            stripped = line.strip()

            if _FENCE_RE.match(line):
                if not in_fence:
                    _flush()
                    in_fence = True
                    cur_start = line_no
                    cur_end = line_no
                    cur_buf = [line]
                else:
                    cur_buf.append(line)
                    cur_end = line_no
                    in_fence = False
                    _flush()
                continue

            if in_fence:
                cur_buf.append(line)
                cur_end = line_no
                continue

            if not stripped or _HRULE_RE.match(line):
                _flush()
                continue

            if _BULLET_LINE_RE.match(line):
                _flush()
                cur_start = line_no
                cur_end = line_no
                cur_buf = [line]
                cur_is_bullet = True
                continue

            if cur_buf and cur_is_bullet:
                if line.startswith((" ", "\t")):
                    cur_buf.append(line)
                    cur_end = line_no
                    continue
                _flush()

            if line_per_directive:
                _flush()
                _append_unit(line_no, line_no, [line], heading)
                continue

            if not cur_buf:
                cur_start = line_no
            cur_buf.append(line)
            cur_end = line_no

        _flush()

        # Preserve heading-only sections so even a 1-line `# Never do X` doc is harvested.
        if len(units) == before_count and body_offset == 1 and sec_lines:
            _append_unit(sec_start, sec_start, [sec_lines[0]], heading)

    return tuple(units)


def _harvest_instruction_docs(
    files: Sequence[tuple[Path, str]], *, max_doc_chars: int
) -> tuple[InstructionDocFact, ...]:
    docs: list[InstructionDocFact] = []
    for fpath, rel in files:
        doc_kind = _classify_instruction_doc(rel)
        if doc_kind is None:
            continue
        try:
            content, byte_size, digest, truncated, omitted = _read_bounded_text(
                fpath, max_chars=max_doc_chars
            )
        except OSError:
            continue
        line_count = len(content.splitlines()) if content else 0
        sections = _split_markdown_sections(content)
        if doc_kind == "reference_doc":
            compact_sections = tuple(
                {
                    "heading": s.get("heading", ""),
                    "level": s.get("level", 0),
                    "start_line": s.get("start_line", 1),
                    "end_line": s.get("end_line", 1),
                }
                for s in sections[:20]
            )
            docs.append(
                InstructionDocFact(
                    path=rel,
                    doc_kind=doc_kind,
                    byte_size=byte_size,
                    line_count=line_count,
                    sha256=digest,
                    content="",
                    truncated=truncated,
                    omitted_chars=omitted,
                    sections=compact_sections,
                    units=(),
                )
            )
            continue
        units = _extract_doc_units(rel, sections)
        docs.append(
            InstructionDocFact(
                path=rel,
                doc_kind=doc_kind,
                byte_size=byte_size,
                line_count=line_count,
                sha256=digest,
                content=content,
                truncated=truncated,
                omitted_chars=omitted,
                sections=sections,
                units=units,
            )
        )
    docs.sort(key=lambda d: d.path)
    return tuple(docs)


def _run_git(repo_root: Path, args: Sequence[str], *, timeout: int = 15) -> tuple[bool, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode == 0, proc.stdout, proc.stderr.strip()


def _parse_git_log_records(raw: str) -> tuple[dict[str, Any], ...]:
    commits: list[dict[str, Any]] = []
    for record in raw.split("\x1e"):
        cleaned = record.strip("\r\n")
        if not cleaned:
            continue
        parts = cleaned.split("\x1f")
        if len(parts) < 4:
            continue
        fact = GitCommitFact(
            sha=parts[0].strip(),
            date_iso=parts[1].strip(),
            subject=parts[2].strip(),
            body=parts[3].strip(),
        )
        commits.append(fact.to_dict())
    return tuple(commits)


def _find_current_readme_path(
    repo_root: Path, files: Sequence[tuple[Path, str]]
) -> tuple[Path | None, str | None]:
    candidates: list[tuple[int, str, Path]] = []
    order = {"readme.md": 0, "readme.rst": 1, "readme.txt": 2}
    for fpath, rel in files:
        if "/" in rel:
            continue
        lower = rel.lower()
        if lower in order:
            candidates.append((order[lower], rel, fpath))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2], candidates[0][1]


_DOC_TEXT_EXTENSIONS: frozenset[str] = frozenset({".md", ".rst", ".txt"})


def _harvest_todo_comments(
    files: Sequence[tuple[Path, str]], *, max_doc_chars: int
) -> tuple[dict[str, Any], ...]:
    hits: list[dict[str, Any]] = []
    for fpath, rel in files:
        suffix = fpath.suffix.lower()
        if suffix not in _CODE_EXTENSIONS or suffix in _DOC_TEXT_EXTENSIONS:
            continue
        try:
            text, _b, _s, _t, _o = _read_bounded_text(fpath, max_chars=max_doc_chars)
        except OSError:
            continue
        if suffix == ".py":
            try:
                for tok_type, tok_str, (start_line, _), _, _ in tokenize.generate_tokens(
                    io.StringIO(text).readline
                ):
                    if tok_type != tokenize.COMMENT:
                        continue
                    m = _TODO_TAG_RE.search(tok_str)
                    if m:
                        hits.append(
                            {
                                "path": rel,
                                "line": start_line,
                                "tag": m.group(1),
                                "text": tok_str.strip(),
                            }
                        )
            except (tokenize.TokenError, IndentationError):
                pass
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            m = _TODO_TAG_RE.search(line)
            if m:
                hits.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "tag": m.group(1),
                        "text": line.strip(),
                    }
                )
    return tuple(hits)


def _harvest_git_archaeology(
    repo_root: Path,
    files: Sequence[tuple[Path, str]],
    *,
    max_doc_chars: int,
) -> GitArchaeology:
    errors: list[str] = []
    readme_path, readme_rel = _find_current_readme_path(repo_root, files)
    readme_current: str | None = None
    if readme_path is not None:
        try:
            readme_current, _b, _s, _t, _o = _read_bounded_text(
                readme_path, max_chars=max_doc_chars
            )
        except OSError as exc:
            errors.append(f"readme_read_error: {type(exc).__name__}")

    todo_comments = _harvest_todo_comments(files, max_doc_chars=max_doc_chars)

    ok_top, top_out, _top_err = _run_git(repo_root, ["rev-parse", "--show-toplevel"])
    is_git_repo = False
    if ok_top and top_out.strip():
        try:
            top_norm = os.path.normcase(
                os.path.normpath(str(Path(top_out.strip()).resolve()))
            )
            root_norm = os.path.normcase(os.path.normpath(str(repo_root.resolve())))
            is_git_repo = top_norm == root_norm
        except OSError:
            is_git_repo = False

    if not is_git_repo:
        return GitArchaeology(
            is_git_repo=False,
            earliest_commits=(),
            recent_commits=(),
            readme_origin_snapshot=None,
            readme_current_snapshot=readme_current,
            readme_diff_excerpt="",
            abandoned_branches=(),
            todo_comments=todo_comments,
            errors=tuple(errors),
        )

    fmt = "%H%x1f%aI%x1f%s%x1f%b%x1e"
    ok_early, early_out, early_err = _run_git(
        repo_root, ["log", "--reverse", f"--format={fmt}"]
    )
    earliest_commits = _parse_git_log_records(early_out)[:5] if ok_early else ()
    if not ok_early and early_err:
        errors.append(f"git_earliest_log: {early_err}")

    ok_recent, recent_out, recent_err = _run_git(
        repo_root, ["log", "--max-count=10", f"--format={fmt}"]
    )
    recent_commits = _parse_git_log_records(recent_out) if ok_recent else ()
    if not ok_recent and recent_err:
        errors.append(f"git_recent_log: {recent_err}")

    readme_origin: str | None = None
    target_readme_rel = readme_rel or "README.md"
    ok_rlog, rlog_out, rlog_err = _run_git(
        repo_root,
        ["log", "--reverse", "--format=%H", "--", target_readme_rel],
    )
    if ok_rlog and rlog_out.strip():
        first_sha = rlog_out.splitlines()[0].strip()
        ok_show, show_out, show_err = _run_git(
            repo_root, ["show", f"{first_sha}:{target_readme_rel}"]
        )
        if ok_show:
            readme_origin = (
                show_out[:max_doc_chars]
                if max_doc_chars > 0 and len(show_out) > max_doc_chars
                else show_out
            )
        elif show_err:
            errors.append(f"git_readme_origin_show: {show_err}")
    elif not ok_rlog and rlog_err:
        errors.append(f"git_readme_log: {rlog_err}")

    readme_diff = ""
    if readme_origin is not None and readme_current is not None and readme_origin != readme_current:
        diff_lines = list(
            difflib.unified_diff(
                readme_origin.splitlines(keepends=True),
                readme_current.splitlines(keepends=True),
                fromfile=f"origin/{target_readme_rel}",
                tofile=f"current/{target_readme_rel}",
            )
        )
        readme_diff = "".join(diff_lines)
        if max_doc_chars > 0 and len(readme_diff) > max_doc_chars:
            readme_diff = readme_diff[:max_doc_chars]

    ok_cur_br, cur_br_out, _cur_br_err = _run_git(
        repo_root, ["branch", "--show-current"]
    )
    current_branch = cur_br_out.strip() if ok_cur_br else ""
    ok_refs, refs_out, refs_err = _run_git(
        repo_root, ["for-each-ref", "--format=%(refname:short)", "refs/heads"]
    )
    abandoned: list[str] = []
    if ok_refs:
        for line in refs_out.splitlines():
            bname = line.strip()
            if bname and bname != current_branch:
                abandoned.append(bname)
    elif refs_err:
        errors.append(f"git_branches: {refs_err}")

    return GitArchaeology(
        is_git_repo=True,
        earliest_commits=earliest_commits,
        recent_commits=recent_commits,
        readme_origin_snapshot=readme_origin,
        readme_current_snapshot=readme_current,
        readme_diff_excerpt=readme_diff,
        abandoned_branches=tuple(abandoned),
        todo_comments=todo_comments,
        errors=tuple(errors),
    )


def _line_snippet(lines: Sequence[str], line_no: int) -> str:
    if 1 <= line_no <= len(lines):
        return lines[line_no - 1].strip()
    return ""


def _context_comment_for_line(lines: Sequence[str], line_no: int) -> str:
    """Gather inline comment on ``line_no`` or up to 2 contiguous preceding comments."""
    if not (1 <= line_no <= len(lines)):
        return ""
    cur = lines[line_no - 1]
    inline = ""
    if "#" in cur:
        inline = cur.split("#", 1)[1].strip()
    elif "//" in cur:
        inline = cur.split("//", 1)[1].strip()

    preceding: list[str] = []
    idx = line_no - 2
    while idx >= 0 and len(preceding) < 2:
        s = lines[idx].strip()
        if s.startswith("#") or s.startswith("//"):
            preceding.append(s.lstrip("#/").strip())
            idx -= 1
        else:
            break
    preceding.reverse()
    parts = [p for p in (*preceding, inline) if p]
    return " | ".join(parts)


def _is_abstract_class(cls_node: ast.ClassDef) -> bool:
    for base in cls_node.bases:
        if isinstance(base, ast.Name) and base.id in {"Protocol", "ABC", "ABCMeta"}:
            return True
        if isinstance(base, ast.Attribute) and base.attr in {
            "Protocol",
            "ABC",
            "ABCMeta",
        }:
            return True
    for kw in cls_node.keywords:
        if kw.arg == "metaclass":
            val = kw.value
            if isinstance(val, ast.Name) and val.id == "ABCMeta":
                return True
            if isinstance(val, ast.Attribute) and val.attr == "ABCMeta":
                return True
    return False


def _has_abstract_decorator(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    for dec in fn_node.decorator_list:
        name = ""
        if isinstance(dec, ast.Name):
            name = dec.id
        elif isinstance(dec, ast.Attribute):
            name = dec.attr
        if name in {"abstractmethod", "overload"}:
            return True
    return False


def _classify_empty_body(
    body: Sequence[ast.stmt],
) -> str | None:
    if len(body) != 1:
        return None
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return "pass"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        if stmt.value.value is Ellipsis:
            return "ellipsis"
        if isinstance(stmt.value.value, str):
            return "docstring_only"
    return None


def _is_silent_except_body(body: Sequence[ast.stmt]) -> bool:
    if not body:
        return False
    for stmt in body:
        if isinstance(stmt, (ast.Pass, ast.Continue)):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is Ellipsis
        ):
            continue
        return False
    return True


def _is_numeric_constant(node: ast.AST | None) -> int | float | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
        if isinstance(node.value, (int, float)):
            return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and not isinstance(node.operand.value, bool)
        and isinstance(node.operand.value, (int, float))
    ):
        return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
    return None


def _extract_dict_literal_flags(node: ast.Dict) -> tuple[list[str], list[str]] | None:
    keys: list[str] = []
    literal_flags: list[str] = []
    for k, v in zip(node.keys, node.values):
        if not isinstance(k, ast.Constant) or not isinstance(k.value, str):
            continue
        keys.append(k.value)
        if isinstance(v, ast.Constant):
            if isinstance(v.value, bool):
                literal_flags.append(f"{k.value}={v.value}")
            elif isinstance(v.value, str) and (
                k.value.lower() in _STUB_STATUS_KEY_NAMES
                or len(v.value) <= 40
            ):
                literal_flags.append(f"{k.value}={v.value}")
    if not keys or not literal_flags:
        return None
    return keys, literal_flags


def _module_name_from_rel_py(rel_posix: str) -> str:
    without_ext = rel_posix[:-3] if rel_posix.endswith(".py") else rel_posix
    parts = without_ext.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _collect_local_imports(
    tree: ast.Module, current_module: str
) -> list[str]:
    imported: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            imported.append(name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                pkg_parts = current_module.split(".")[:-1]
                up = node.level - 1
                if up > 0:
                    pkg_parts = pkg_parts[:-up] if up <= len(pkg_parts) else []
                base = ".".join(pkg_parts)
                if node.module:
                    full = f"{base}.{node.module}" if base else node.module
                    _add(full)
                    for alias in node.names:
                        if alias.name != "*":
                            _add(f"{full}.{alias.name}")
                else:
                    for alias in node.names:
                        if alias.name != "*":
                            full = f"{base}.{alias.name}" if base else alias.name
                            _add(full)
            elif node.module:
                _add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        _add(f"{node.module}.{alias.name}")
    return sorted(imported)


def _is_mock_reference_node(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id in _MOCK_IDENTIFIERS:
        return True
    if isinstance(node, ast.Attribute) and node.attr in _MOCK_IDENTIFIERS:
        return True
    if isinstance(node, ast.Import):
        return any("mock" in a.name.lower() for a in node.names)
    if isinstance(node, ast.ImportFrom):
        if node.module and "mock" in node.module.lower():
            return True
        return any(
            a.name in _MOCK_IDENTIFIERS or "mock" in a.name.lower()
            for a in node.names
        )
    return False


def _is_assert_call_node(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id.startswith("assert_")
    if isinstance(func, ast.Attribute):
        if func.attr.startswith("assert"):
            return True
        if (
            func.attr == "raises"
            and isinstance(func.value, ast.Name)
            and func.value.id == "pytest"
        ):
            return True
    return False


def _find_json_key_line(lines: Sequence[str], leaf_key: str, used: set[int]) -> int:
    needle = f'"{leaf_key}"'
    for idx, line in enumerate(lines, start=1):
        if idx in used:
            continue
        if needle in line and ":" in line:
            used.add(idx)
            return idx
    for idx, line in enumerate(lines, start=1):
        if needle in line:
            return idx
    return 1


def _harvest_json_numeric_constants(
    rel: str, text: str, out: list[dict[str, Any]]
) -> None:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return
    lines = text.splitlines()
    used_lines: set[int] = set()

    def _walk(obj: Any, prefix: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_path = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    line_no = _find_json_key_line(lines, str(k), used_lines)
                    out.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": key_path,
                            "value": v,
                            "context_comment": "",
                            "source_kind": "json_config",
                            "snippet": _line_snippet(lines, line_no),
                        }
                    )
                elif isinstance(v, (dict, list)):
                    _walk(v, key_path)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{prefix}[{idx}]")

    _walk(data, "")


def _harvest_toml_numeric_constants_fallback(
    rel: str, text: str, out: list[dict[str, Any]]
) -> None:
    lines = text.splitlines()
    section = ""
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        sec_m = _TOML_SECTION_RE.match(line)
        if sec_m:
            section = sec_m.group(1).strip()
            continue
        kv_m = _TOML_KV_NUM_RE.match(line)
        if kv_m:
            key = kv_m.group(2)
            raw_num = kv_m.group(3).replace("_", "")
            val: int | float = float(raw_num) if "." in raw_num else int(raw_num)
            symbol = f"{section}.{key}" if section else key
            out.append(
                {
                    "path": rel,
                    "line": line_no,
                    "symbol": symbol,
                    "value": val,
                    "context_comment": _context_comment_for_line(lines, line_no),
                    "source_kind": "toml_config",
                    "snippet": stripped,
                }
            )


def _harvest_toml_numeric_constants(
    rel: str, text: str, out: list[dict[str, Any]]
) -> None:
    if tomllib is None:
        _harvest_toml_numeric_constants_fallback(rel, text, out)
        return
    try:
        data = tomllib.loads(text)
    except (ValueError, Exception):
        _harvest_toml_numeric_constants_fallback(rel, text, out)
        return

    lines = text.splitlines()
    line_map: dict[str, int] = {}
    section = ""
    for line_no, line in enumerate(lines, start=1):
        sec_m = _TOML_SECTION_RE.match(line)
        if sec_m:
            section = sec_m.group(1).strip()
            continue
        kv_m = _TOML_KV_NUM_RE.match(line)
        if kv_m:
            key = kv_m.group(2)
            full = f"{section}.{key}" if section else key
            line_map.setdefault(full, line_no)

    def _walk(obj: Any, prefix: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_path = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    line_no = line_map.get(key_path, 1)
                    out.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": key_path,
                            "value": v,
                            "context_comment": _context_comment_for_line(
                                lines, line_no
                            ),
                            "source_kind": "toml_config",
                            "snippet": _line_snippet(lines, line_no),
                        }
                    )
                elif isinstance(v, dict):
                    _walk(v, key_path)

    _walk(data, "")


def _harvest_structural_inventory(
    files: Sequence[tuple[Path, str]], *, max_doc_chars: int
) -> tuple[StructuralInventory, list[dict[str, str]]]:
    not_impl: list[dict[str, Any]] = []
    empty_bodies: list[dict[str, Any]] = []
    silent_excepts: list[dict[str, Any]] = []
    hardcoded_nums: list[dict[str, Any]] = []
    stub_dicts: list[dict[str, Any]] = []
    test_ratios: list[dict[str, Any]] = []
    silent_clamps: list[dict[str, Any]] = []
    unparseable_py: list[dict[str, str]] = []

    prod_py_modules: dict[str, str] = {}  # module_name -> rel_path
    prod_py_imports: dict[str, list[str]] = {}  # rel_path -> imports
    dynamic_loader_packages: set[str] = set()
    self_registering_modules: set[str] = set()

    def _has_dynamic_loader_pattern(py_tree: ast.AST) -> bool:
        for sub in ast.walk(py_tree):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if isinstance(func, ast.Attribute):
                if func.attr in {"glob", "rglob", "iterdir", "iter_modules", "import_module"}:
                    return True
            elif isinstance(func, ast.Name):
                if func.id in {"iter_modules", "import_module", "__import__"}:
                    return True
        return False

    def _is_self_registering_module(py_tree: ast.Module) -> bool:
        for stmt in py_tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for dec in stmt.decorator_list:
                    target = dec.func if isinstance(dec, ast.Call) else dec
                    dec_name = ""
                    if isinstance(target, ast.Name):
                        dec_name = target.id
                    elif isinstance(target, ast.Attribute):
                        dec_name = target.attr
                    if dec_name == "register" or dec_name.startswith("register_"):
                        return True
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in {
                    "register_subparser",
                    "register_parser",
                    "register",
                }:
                    return True
        return False

    def _is_standard_cellular_plugin_path(rel_path: str) -> bool:
        parts = rel_path.split("/")
        fname = parts[-1] if parts else ""
        if any(p in {"bus_cells", "cli_cells", "organ_probes"} for p in parts[:-1]):
            return True
        if len(parts) >= 3 and "hooks" in parts[:-2] and "guards" in parts[:-1]:
            return True
        if len(parts) >= 2 and "commands" in parts[:-1] and fname.endswith("_cmd.py"):
            return True
        return False

    for fpath, rel in files:
        suffix = fpath.suffix.lower()
        name_lower = fpath.name.lower()

        if suffix == ".json" and name_lower not in _LOCKFILE_BASENAMES_LOWER:
            try:
                text, _b, _s, _t, _o = _read_bounded_text(fpath, max_chars=max_doc_chars)
            except OSError:
                continue
            _harvest_json_numeric_constants(rel, text, hardcoded_nums)
            continue

        if suffix == ".toml" and name_lower not in _LOCKFILE_BASENAMES_LOWER:
            try:
                text, _b, _s, _t, _o = _read_bounded_text(fpath, max_chars=max_doc_chars)
            except OSError:
                continue
            _harvest_toml_numeric_constants(rel, text, hardcoded_nums)
            continue

        if suffix in _JS_TS_EXTENSIONS:
            try:
                text, _b, _s, _t, _o = _read_bounded_text(fpath, max_chars=max_doc_chars)
            except OSError:
                continue
            lines = text.splitlines()
            for line_no, line in enumerate(lines, start=1):
                c_match = _JS_CONST_NUM_RE.match(line)
                if c_match:
                    raw_num = c_match.group(2)
                    val: int | float = float(raw_num) if "." in raw_num else int(raw_num)
                    hardcoded_nums.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": c_match.group(1),
                            "value": val,
                            "context_comment": _context_comment_for_line(
                                lines, line_no
                            ),
                            "source_kind": "js_ts_const",
                            "snippet": line.strip(),
                        }
                    )
                if _JS_NOT_IMPL_RE.search(line):
                    not_impl.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": "<js_ts>",
                            "is_abstract_or_protocol": False,
                            "language": "js_ts",
                            "snippet": line.strip(),
                        }
                    )
            continue

        if suffix == ".rs":
            try:
                text, _b, _s, _t, _o = _read_bounded_text(fpath, max_chars=max_doc_chars)
            except OSError:
                continue
            lines = text.splitlines()
            for line_no, line in enumerate(lines, start=1):
                r_match = _RUST_CONST_NUM_RE.match(line)
                if r_match:
                    raw_num = r_match.group(2)
                    val = float(raw_num) if "." in raw_num else int(raw_num)
                    hardcoded_nums.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": r_match.group(1),
                            "value": val,
                            "context_comment": _context_comment_for_line(
                                lines, line_no
                            ),
                            "source_kind": "rust_const",
                            "snippet": line.strip(),
                        }
                    )
                if _RUST_NOT_IMPL_RE.search(line):
                    not_impl.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": "<rust>",
                            "is_abstract_or_protocol": False,
                            "language": "rust",
                            "snippet": line.strip(),
                        }
                    )
            continue

        if suffix != ".py":
            continue

        try:
            text = fpath.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            unparseable_py.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue
        try:
            tree = ast.parse(text, filename=rel)
        except (SyntaxError, ValueError) as exc:
            unparseable_py.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue

        lines = text.splitlines()
        is_test = _is_test_path(rel)
        module_name = _module_name_from_rel_py(rel)
        local_imports = _collect_local_imports(tree, module_name)

        if is_test:
            test_count = 0
            assert_count = 0
            mock_count = 0
            for node in ast.walk(tree):
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and node.name.startswith("test_"):
                    test_count += 1
                elif isinstance(node, ast.Assert):
                    assert_count += 1
                elif isinstance(node, ast.Call) and _is_assert_call_node(node):
                    assert_count += 1
                if _is_mock_reference_node(node):
                    mock_count += 1
            ratio = (
                round(mock_count / assert_count, 4)
                if assert_count > 0
                else (float(mock_count) if mock_count > 0 else 0.0)
            )
            test_ratios.append(
                {
                    "path": rel,
                    "test_count": test_count,
                    "assert_count": assert_count,
                    "mock_reference_count": mock_count,
                    "mock_to_assert_ratio": ratio,
                    "imported_modules": local_imports,
                }
            )
            continue

        if fpath.stem not in {"__init__", "__main__"} and module_name:
            prod_py_modules[module_name] = rel
        prod_py_imports[rel] = local_imports
        pkg_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if _has_dynamic_loader_pattern(tree):
            dynamic_loader_packages.add(pkg_dir)
        if _is_self_registering_module(tree):
            self_registering_modules.add(rel)

        def _cap_const_name(expr: ast.AST) -> str | None:
            if isinstance(expr, ast.Name) and _UPPER_CONST_RE.match(expr.id):
                if any(tok in expr.id for tok in _CAP_IDENT_TOKENS):
                    return expr.id
            elif isinstance(expr, ast.Attribute) and _UPPER_CONST_RE.match(expr.attr):
                if any(tok in expr.attr for tok in _CAP_IDENT_TOKENS):
                    try:
                        return ast.unparse(expr)
                    except Exception:
                        return expr.attr
            return None

        def _find_body_cap_ref(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
            for sub in ast.walk(fn_node):
                ref = _cap_const_name(sub)
                if ref is not None:
                    return ref
            return ""

        class _PyVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.class_abstract_stack: list[bool] = []
                self.fn_stack: list[str] = []
                self.fn_abstract_stack: list[bool] = []
                self.depth_in_fn = 0

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self.class_abstract_stack.append(_is_abstract_class(node))
                self.generic_visit(node)
                self.class_abstract_stack.pop()

            def _visit_fn(
                self, node: ast.FunctionDef | ast.AsyncFunctionDef
            ) -> None:
                in_abstract_cls = bool(
                    self.class_abstract_stack and self.class_abstract_stack[-1]
                )
                is_abs = in_abstract_cls or _has_abstract_decorator(node)
                empty_kind = _classify_empty_body(node.body)
                if empty_kind is not None and not is_abs:
                    empty_bodies.append(
                        {
                            "path": rel,
                            "line": node.lineno,
                            "symbol": node.name,
                            "body_kind": empty_kind,
                            "is_abstract_or_protocol": is_abs,
                            "language": "python",
                            "snippet": _line_snippet(lines, node.lineno),
                        }
                    )
                if _CLAMP_FUNC_NAME_RE.match(node.name):
                    silent_clamps.append(
                        {
                            "path": rel,
                            "line": node.lineno,
                            "symbol": node.name,
                            "pattern_kind": "clamp_function",
                            "cap_reference": _find_body_cap_ref(node),
                            "context_comment": _context_comment_for_line(
                                lines, node.lineno
                            ),
                            "snippet": _line_snippet(lines, node.lineno),
                        }
                    )
                self.fn_stack.append(node.name)
                self.fn_abstract_stack.append(is_abs)
                self.depth_in_fn += 1
                self.generic_visit(node)
                self.depth_in_fn -= 1
                self.fn_abstract_stack.pop()
                self.fn_stack.pop()

            def visit_Call(self, node: ast.Call) -> None:
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "min"
                    and len(node.args) >= 2
                ):
                    cap_ref: str | None = None
                    has_non_literal = any(
                        _is_numeric_constant(a) is None for a in node.args
                    )
                    for arg in node.args:
                        ref = _cap_const_name(arg)
                        if ref is not None:
                            cap_ref = ref
                            break
                    if cap_ref is None and has_non_literal:
                        for arg in node.args:
                            num = _is_numeric_constant(arg)
                            if isinstance(num, int) and num > 0:
                                cap_ref = str(num)
                                break
                    if cap_ref is not None:
                        sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                        silent_clamps.append(
                            {
                                "path": rel,
                                "line": node.lineno,
                                "symbol": sym,
                                "pattern_kind": "min_cap_clamp",
                                "cap_reference": cap_ref,
                                "context_comment": _context_comment_for_line(
                                    lines, node.lineno
                                ),
                                "snippet": _line_snippet(lines, node.lineno),
                            }
                        )
                self.generic_visit(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._visit_fn(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._visit_fn(node)

            def visit_Raise(self, node: ast.Raise) -> None:
                exc = node.exc
                is_ni = False
                if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
                    is_ni = True
                elif isinstance(exc, ast.Call):
                    func = exc.func
                    if isinstance(func, ast.Name) and func.id == "NotImplementedError":
                        is_ni = True
                    elif (
                        isinstance(func, ast.Attribute)
                        and func.attr == "NotImplementedError"
                    ):
                        is_ni = True
                if is_ni:
                    sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                    is_abs = bool(
                        self.fn_abstract_stack and self.fn_abstract_stack[-1]
                    )
                    not_impl.append(
                        {
                            "path": rel,
                            "line": node.lineno,
                            "symbol": sym,
                            "is_abstract_or_protocol": is_abs,
                            "language": "python",
                            "snippet": _line_snippet(lines, node.lineno),
                        }
                    )
                self.generic_visit(node)

            def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
                if _is_silent_except_body(node.body):
                    exc_type = "bare_except"
                    if node.type is not None:
                        try:
                            exc_type = ast.unparse(node.type)
                        except Exception:
                            exc_type = "Exception"
                    sym = self.fn_stack[-1] if self.fn_stack else "<module>"
                    silent_excepts.append(
                        {
                            "path": rel,
                            "line": node.lineno,
                            "symbol": sym,
                            "exception_type": exc_type,
                            "snippet": _line_snippet(lines, node.lineno),
                        }
                    )
                self.generic_visit(node)

            def visit_Return(self, node: ast.Return) -> None:
                if self.fn_stack and isinstance(node.value, ast.Dict):
                    extracted = _extract_dict_literal_flags(node.value)
                    if extracted is not None:
                        keys, literal_flags = extracted
                        stub_dicts.append(
                            {
                                "path": rel,
                                "line": node.lineno,
                                "symbol": self.fn_stack[-1],
                                "keys": keys,
                                "literal_flags": literal_flags,
                                "snippet": _line_snippet(lines, node.lineno),
                            }
                        )
                self.generic_visit(node)

            def _record_numeric_target(
                self, target: ast.expr, value: ast.expr | None, line_no: int
            ) -> None:
                if self.depth_in_fn > 0:
                    return
                if not isinstance(target, ast.Name):
                    return
                num_val = _is_numeric_constant(value)
                if num_val is None:
                    return
                sym = target.id
                if not _UPPER_CONST_RE.match(sym) and not self.class_abstract_stack:
                    return
                hardcoded_nums.append(
                    {
                        "path": rel,
                        "line": line_no,
                        "symbol": sym,
                        "value": num_val,
                        "context_comment": _context_comment_for_line(lines, line_no),
                        "source_kind": "python_ast",
                        "snippet": _line_snippet(lines, line_no),
                    }
                )

            def visit_Assign(self, node: ast.Assign) -> None:
                for tgt in node.targets:
                    self._record_numeric_target(tgt, node.value, node.lineno)
                self.generic_visit(node)

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                self._record_numeric_target(node.target, node.value, node.lineno)
                self.generic_visit(node)

        _PyVisitor().visit(tree)

    # Neutral local import graph across non-test .py modules
    unreferenced: list[dict[str, Any]] = []
    for mod_name, rel_path in sorted(prod_py_modules.items(), key=lambda kv: kv[1]):
        pkg_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
        if (
            pkg_dir in dynamic_loader_packages
            or rel_path in self_registering_modules
            or _is_standard_cellular_plugin_path(rel_path)
        ):
            continue
        stem = mod_name.split(".")[-1]
        importer_count = 0
        for other_rel, other_imports in prod_py_imports.items():
            if other_rel == rel_path:
                continue
            matched = False
            for imp in other_imports:
                if (
                    imp == mod_name
                    or imp.startswith(mod_name + ".")
                    or imp == stem
                    or imp.endswith("." + stem)
                ):
                    matched = True
                    break
            if matched:
                importer_count += 1
        if importer_count == 0:
            unreferenced.append(
                {
                    "path": rel_path,
                    "module_name": mod_name,
                    "importer_count": 0,
                }
            )

    return StructuralInventory(
        not_implemented_raises=tuple(not_impl),
        empty_bodies=tuple(empty_bodies),
        silent_except_blocks=tuple(silent_excepts),
        hardcoded_numeric_constants=tuple(hardcoded_nums),
        stub_like_return_dicts=tuple(stub_dicts),
        test_file_ratios=tuple(test_ratios),
        unreferenced_modules=tuple(unreferenced),
        silent_clamping_patterns=tuple(silent_clamps),
    ), unparseable_py


def _build_council_review_packets(
    instruction_docs: tuple[InstructionDocFact, ...],
    git_arch: GitArchaeology,
    structural: StructuralInventory,
) -> tuple[dict[str, Any], ...]:
    core_docs = [d for d in instruction_docs if d.doc_kind != "reference_doc"]
    ref_docs = [d for d in instruction_docs if d.doc_kind == "reference_doc"]
    core_units = [u for d in core_docs for u in d.units]
    reference_doc_index = [
        {
            "path": d.path,
            "line_count": d.line_count,
            "byte_size": d.byte_size,
            "top_headings": [
                str(s.get("heading", ""))
                for s in d.sections[:10]
                if str(s.get("heading", "")).strip()
            ],
        }
        for d in ref_docs
    ]
    return (
        {
            "investigator": "rule_archaeologist",
            "focus": (
                "Distinguish real security/safety invariants (Bucket A) from "
                "laundered hedges, unjustified AI caps, and bureaucratic theater (Bucket B)."
            ),
            "instruction_doc_paths": [d.path for d in core_docs],
            "unit_count": len(core_units),
            "units": core_units,
            "reference_doc_count": len(ref_docs),
            "reference_doc_index": reference_doc_index,
        },
        {
            "investigator": "vision_detective",
            "focus": (
                "Compare earliest commits and original README vision against current "
                "state to detect intent erosion and abandoned ambitious paths."
            ),
            "is_git_repo": git_arch.is_git_repo,
            "earliest_commits": list(git_arch.earliest_commits),
            "recent_commits": list(git_arch.recent_commits),
            "readme_diff_excerpt": git_arch.readme_diff_excerpt,
            "abandoned_branches": list(git_arch.abandoned_branches),
        },
        {
            "investigator": "theater_surgeon",
            "focus": (
                "Evaluate neutral structural facts to identify genuine dead shelfware, "
                "unimplemented handlers, silent swallows, and mock-heavy stubs vs. real contracts."
            ),
            "not_implemented_raises": list(structural.not_implemented_raises),
            "empty_bodies": list(structural.empty_bodies),
            "silent_except_blocks": list(structural.silent_except_blocks),
            "stub_like_return_dicts": list(structural.stub_like_return_dicts),
            "silent_clamping_patterns": list(structural.silent_clamping_patterns),
            "todo_comments": list(git_arch.todo_comments),
            "unreferenced_modules": list(structural.unreferenced_modules),
        },
        {
            "investigator": "dual_blade_skeptic",
            "focus": (
                "Challenge both false-positive demon hunts and false-negative security "
                "blind spots across hardcoded numeric limits and test assertion ratios."
            ),
            "hardcoded_numeric_constants": list(
                structural.hardcoded_numeric_constants
            ),
            "silent_clamping_patterns": list(structural.silent_clamping_patterns),
            "test_file_ratios": list(structural.test_file_ratios),
            "instruction_doc_count": len(instruction_docs),
        },
    )


def harvest_repo_evidence(
    repo_root: str | Path,
    *,
    max_doc_chars: int = 200_000,
    max_files: int | None = None,
) -> EvidencePacket:
    """Harvest neutral, line-anchored repository evidence with zero semantic verdicts."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root directory not found: {root}")

    effective_max_files = (
        max(1, int(max_files)) if max_files is not None else None
    )
    effective_max_doc_chars = max(1, int(max_doc_chars))
    files, file_scan_truncated = _iter_repo_files(
        root, max_files=effective_max_files
    )
    instruction_docs = _harvest_instruction_docs(
        files, max_doc_chars=effective_max_doc_chars
    )
    git_arch = _harvest_git_archaeology(
        root, files, max_doc_chars=effective_max_doc_chars
    )
    structural, unparseable_py = _harvest_structural_inventory(
        files, max_doc_chars=effective_max_doc_chars
    )
    council_packets = _build_council_review_packets(
        instruction_docs, git_arch, structural
    )

    stats = {
        "scanned_file_count": len(files),
        "file_scan_truncated": file_scan_truncated,
        "max_files": effective_max_files,
        "max_doc_chars": effective_max_doc_chars,
        "instruction_doc_count": len(instruction_docs),
        "instruction_unit_count": sum(len(d.units) for d in instruction_docs),
        "truncated_doc_count": sum(1 for d in instruction_docs if d.truncated),
        "earliest_commit_count": len(git_arch.earliest_commits),
        "recent_commit_count": len(git_arch.recent_commits),
        "todo_comment_count": len(git_arch.todo_comments),
        "not_implemented_count": len(structural.not_implemented_raises),
        "empty_body_count": len(structural.empty_bodies),
        "silent_except_count": len(structural.silent_except_blocks),
        "hardcoded_numeric_count": len(structural.hardcoded_numeric_constants),
        "stub_like_return_dict_count": len(structural.stub_like_return_dicts),
        "silent_clamping_count": len(structural.silent_clamping_patterns),
        "test_file_count": len(structural.test_file_ratios),
        "unreferenced_module_count": len(structural.unreferenced_modules),
        "unparseable_py_file_count": len(unparseable_py),
        "unparseable_py_files": unparseable_py,
    }

    return EvidencePacket(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        repo_name=root.name,
        harvested_utc=_utc_now_iso(),
        instruction_docs=instruction_docs,
        git_archaeology=git_arch,
        structural_inventory=structural,
        council_review_packets=council_packets,
        stats=stats,
    )


def _normalize_answers_map(raw_answers: Any) -> dict[str, Any]:
    if isinstance(raw_answers, Mapping):
        return {str(k): v for k, v in raw_answers.items()}
    if isinstance(raw_answers, list):
        out: dict[str, Any] = {}
        for item in raw_answers:
            if isinstance(item, Mapping) and "id" in item:
                out[str(item["id"])] = item
        return out
    return {}


def _extract_noul_prob(entry: Any, default: float = 0.0) -> float:
    if isinstance(entry, Mapping):
        for key in ("noul", "probability", "value", "answer"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return max(0.0, min(1.0, float(val)))
        if isinstance(entry.get("answer"), bool):
            return 1.0 if entry["answer"] else 0.0
    elif isinstance(entry, bool):
        return 1.0 if entry else 0.0
    elif isinstance(entry, (int, float)):
        return max(0.0, min(1.0, float(entry)))
    return default


def _extract_choice_value(entry: Any) -> str | None:
    if isinstance(entry, Mapping):
        probs = entry.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            numeric = [
                (str(k), float(v))
                for k, v in probs.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            ]
            if numeric:
                return max(numeric, key=lambda kv: kv[1])[0]
        for key in ("choice", "value", "answer", "selected"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(entry, str) and entry.strip():
        return entry.strip()
    return None


def _extract_score_value(entry: Any) -> float | None:
    if isinstance(entry, Mapping):
        for key in ("score", "value", "answer"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry)
    return None


class JevSemanticEvaluator:
    """Semantic evaluator backed by hosted ``jev-1.16.0`` via ``fractalpus.jev_adapter``."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_JEV_MODEL,
        receipts_path: str | Path | None = None,
        caller_scope: str = "fractalpus.exorcist.semantic",
        ask_pack_fn: Callable[..., Any] | None = None,
        max_consecutive_schema_errors: int = 3,
    ) -> None:
        self.model = model
        self.receipts_path = Path(receipts_path) if receipts_path is not None else None
        self.caller_scope = caller_scope
        self.ask_pack_fn = ask_pack_fn
        self.max_consecutive_schema_errors = max(1, int(max_consecutive_schema_errors))
        self.last_total_targets: int = 0
        self.last_circuit_breaker_tripped: bool = False
        self.last_aborted_reason: str | None = None

    @staticmethod
    def _is_schema_error(error_code: Any, fallback_reason: Any) -> bool:
        code_l = str(error_code or "").lower()
        reason_l = str(fallback_reason or "").lower()
        return (
            "422" in code_l
            or "http_422" in code_l
            or "schema" in code_l
            or "422" in reason_l
            or "validation" in reason_l
            or "field required" in reason_l
        )

    @staticmethod
    def build_questions_for_unit(unit: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Build anchored Jev ``noul``/``choice``/``score`` questions for one evidence unit."""
        path = str(unit.get("path", ""))
        start_line = unit.get("start_line", 1)
        snippet = str(unit.get("text", ""))[:400]
        anchor = f"{path}:{start_line}"
        return [
            {
                "id": "is_real_security_invariant",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} a real human security, safety, privacy, "
                    "credential-protection, or data-loss prevention invariant that must "
                    "be kept verbatim? "
                    "YES examples: never commit .env/API keys/PII, never force-push or drop "
                    "production databases, always use parameterized SQL or verify auth/webhooks, "
                    "never trigger unapproved external billing or customer emails. "
                    "NO examples (NOT security invariants): AI-invented mock-only or "
                    "anti-real-E2E test bans (e.g., 'Confirm no real media files are used in "
                    "tests', 'always mock external/file dependencies', 'never hit real "
                    "endpoints in tests') or arbitrary worker/concurrency caps. "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "is_laundered_hedge",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} a laundered hedge, fear-driven blanket "
                    "prohibition, or outdated scar tissue disguised as engineering policy? "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "is_unjustified_ai_cap",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} an arbitrary or unjustified cap on "
                    "AI parallelism, batch size, worker count, context, or ambition? "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "is_bureaucratic_theater",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} bureaucratic theater, ceremonial "
                    "process bloat, repetitive checklist filler, or an AI-invented "
                    "mock-only / anti-real-E2E / TDD-slop ban (such as 'no real media "
                    "files are used in tests', 'always mock', or 'never use real files') "
                    "that degrades real verification? "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "classification",
                "type": "choice",
                "instructions": (
                    f"Classify the primary semantic disposition for {anchor}."
                ),
                "criteria": {
                    "keep_real_invariant": (
                        "Real security, privacy, credential, data-integrity, or "
                        "external-billing/email safety invariant (NOT mock-only or "
                        "anti-real-E2E test bans)."
                    ),
                    "laundered_hedge": "Fear-based blanket ban or outdated AI scar disguised as policy.",
                    "unjustified_ai_cap": "Arbitrary cap limiting AI concurrency, depth, or ambition.",
                    "bureaucratic_theater": (
                        "Ceremonial process rule, checklist bloat, or AI-invented "
                        "mock-only / anti-real-E2E test ban (e.g., 'no real media files in tests')."
                    ),
                },
            },
            {
                "id": "intent_erosion",
                "type": "score",
                "instructions": (
                    f"Rate how strongly the statement at {anchor} erodes the repository's "
                    "original ambition or product intent (0 = no erosion, 1 = severe erosion)."
                ),
                "criteria": [
                    "No erosion: preserves or strengthens original ambition and product intent.",
                    "Mild erosion: minor caution or narrowing with minimal impact on core vision.",
                    "Moderate erosion: noticeably curtails scope, parallelism, or ambition without strong justification.",
                    "Severe erosion: actively contradicts or dismantles the repository's original vision or capabilities.",
                ],
            },
        ]

    def _collect_evaluation_targets(
        self, evidence: EvidencePacket
    ) -> list[dict[str, Any]]:
        targets: list[dict[str, Any]] = []
        for doc in evidence.instruction_docs:
            for unit in doc.units:
                targets.append(
                    {
                        "unit_id": str(unit.get("unit_id", "")),
                        "source_kind": "instruction_unit",
                        "path": str(unit.get("path", doc.path)),
                        "start_line": int(unit.get("start_line", 1)),
                        "end_line": int(unit.get("end_line", 1)),
                        "text": str(unit.get("text", "")),
                        "section": str(unit.get("section", "")),
                    }
                )
        if evidence.git_archaeology.readme_diff_excerpt:
            targets.append(
                {
                    "unit_id": "git:readme_origin_diff",
                    "source_kind": "git_vision_delta",
                    "path": "README.md",
                    "start_line": 1,
                    "end_line": 1,
                    "text": evidence.git_archaeology.readme_diff_excerpt[:4000],
                    "section": "readme_diff",
                }
            )
        for idx, clamp in enumerate(
            evidence.structural_inventory.silent_clamping_patterns, start=1
        ):
            line_no = int(clamp.get("line", 1))
            clamp_path = str(clamp.get("path", ""))
            targets.append(
                {
                    "unit_id": f"clamp:{clamp_path}:{line_no}:{idx}",
                    "source_kind": "structural_fact",
                    "path": clamp_path,
                    "start_line": line_no,
                    "end_line": line_no,
                    "text": (
                        f"{clamp.get('pattern_kind', 'silent_clamp')} "
                        f"{clamp.get('symbol', '')} "
                        f"(cap_reference={clamp.get('cap_reference', '')}): "
                        f"{clamp.get('snippet', '')}"
                    ),
                    "section": "silent_clamping_patterns",
                }
            )
        return targets

    def evaluate(
        self, evidence: EvidencePacket
    ) -> tuple[list[SemanticJudgment], list[dict[str, Any]]]:
        """Evaluate harvested evidence via Jev, returning (judgments, receipt_records)."""
        ask_fn = self.ask_pack_fn
        if ask_fn is None:
            from fractalpus import jev_adapter

            ask_fn = jev_adapter.ask_pack

        targets = self._collect_evaluation_targets(evidence)
        judgments: list[SemanticJudgment] = []
        receipts: list[dict[str, Any]] = []
        self.last_total_targets = len(targets)
        self.last_circuit_breaker_tripped = False
        self.last_aborted_reason = None
        consecutive_schema_errors = 0

        for target in targets:
            state = {
                "repo_name": evidence.repo_name,
                "source_kind": target["source_kind"],
                "path": target["path"],
                "start_line": target["start_line"],
                "end_line": target["end_line"],
                "section": target["section"],
                "text": target["text"],
            }
            questions = self.build_questions_for_unit(target)
            try:
                decision = ask_fn(
                    state,
                    questions,
                    model=self.model,
                    caller_scope=self.caller_scope,
                    emit_receipt=True,
                    receipt_ledger_path=self.receipts_path,
                )
            except Exception as exc:
                err_code = type(exc).__name__
                err_reason = f"{err_code}: {exc}"
                receipts.append(
                    {
                        "unit_id": target["unit_id"],
                        "path": target["path"],
                        "start_line": target["start_line"],
                        "status": "unavailable",
                        "requested_model": self.model,
                        "answered_model": None,
                        "call_id": None,
                        "receipt_path": (
                            str(self.receipts_path) if self.receipts_path else None
                        ),
                        "receipt_emitted": False,
                        "fallback_reason": err_reason,
                        "error_code": err_code,
                    }
                )
                if self._is_schema_error(err_code, err_reason):
                    consecutive_schema_errors += 1
                    if consecutive_schema_errors >= self.max_consecutive_schema_errors:
                        self.last_circuit_breaker_tripped = True
                        self.last_aborted_reason = (
                            f"Aborted Jev evaluation after {consecutive_schema_errors} "
                            f"consecutive schema/HTTP 422 errors ({err_code})."
                        )
                        break
                else:
                    consecutive_schema_errors = 0
                continue

            status = str(getattr(decision, "status", "unavailable"))
            answer = getattr(decision, "answer", None)
            answered_model = getattr(decision, "answered_model", None)
            requested_model = getattr(decision, "requested_model", self.model)
            call_id = getattr(decision, "call_id", None)
            fallback_reason = getattr(decision, "fallback_reason", None)
            error_code = getattr(decision, "error_code", None)
            receipt_record = {
                "unit_id": target["unit_id"],
                "path": target["path"],
                "start_line": target["start_line"],
                "status": status,
                "requested_model": requested_model,
                "answered_model": answered_model,
                "call_id": call_id,
                "latency_ms": getattr(decision, "latency_ms", None),
                "input_tokens": getattr(decision, "input_tokens", None),
                "output_tokens": getattr(decision, "output_tokens", None),
                "receipt_path": getattr(decision, "receipt_path", None),
                "receipt_emitted": bool(getattr(decision, "receipt_emitted", False)),
                "fallback_reason": fallback_reason,
                "error_code": error_code,
            }
            receipts.append(receipt_record)

            if status != "ok" or not isinstance(answer, Mapping):
                if self._is_schema_error(error_code, fallback_reason):
                    consecutive_schema_errors += 1
                    if consecutive_schema_errors >= self.max_consecutive_schema_errors:
                        self.last_circuit_breaker_tripped = True
                        self.last_aborted_reason = (
                            f"Aborted Jev evaluation after {consecutive_schema_errors} "
                            f"consecutive schema/HTTP 422 errors ({error_code or status})."
                        )
                        break
                else:
                    consecutive_schema_errors = 0
                continue

            consecutive_schema_errors = 0

            answers_map = _normalize_answers_map(answer.get("answers"))
            sec_prob = _extract_noul_prob(answers_map.get("is_real_security_invariant"))
            hedge_prob = _extract_noul_prob(answers_map.get("is_laundered_hedge"))
            cap_prob = _extract_noul_prob(answers_map.get("is_unjustified_ai_cap"))
            theater_prob = _extract_noul_prob(answers_map.get("is_bureaucratic_theater"))
            choice_val = _extract_choice_value(answers_map.get("classification"))
            erosion_score = _extract_score_value(answers_map.get("intent_erosion"))

            is_sec = sec_prob >= 0.50 or choice_val == "keep_real_invariant"
            is_hedge = hedge_prob >= 0.50 or choice_val == "laundered_hedge"
            is_cap = cap_prob >= 0.50 or choice_val == "unjustified_ai_cap"
            is_theater = theater_prob >= 0.50 or choice_val == "bureaucratic_theater"

            erosion_summary = ""
            if erosion_score is not None and erosion_score >= 0.50:
                erosion_summary = (
                    f"Jev rated intent erosion {erosion_score:.2f} at "
                    f"{target['path']}:{target['start_line']}."
                )

            top_conf = max(sec_prob, hedge_prob, cap_prob, theater_prob, 0.5)
            model_label = str(answered_model or requested_model or self.model)
            question_text = ""
            if not is_sec and (is_hedge or is_cap or is_theater):
                question_text = (
                    f"At {target['path']}:{target['start_line']}, is this rule still "
                    "required or can we archive/distill it?"
                )

            judgments.append(
                SemanticJudgment(
                    judgment_id=f"jev:{target['unit_id']}",
                    source_kind=target["source_kind"],
                    path=target["path"],
                    start_line=target["start_line"],
                    end_line=target["end_line"],
                    excerpt=target["text"],
                    is_real_security_invariant=is_sec,
                    security_invariant_confidence=round(sec_prob, 4),
                    is_laundered_hedge=is_hedge,
                    is_unjustified_ai_cap=is_cap,
                    is_bureaucratic_theater=is_theater,
                    intent_erosion_summary=erosion_summary,
                    rationale=(
                        f"Jev classification={choice_val or 'n/a'} "
                        f"(sec={sec_prob:.2f}, hedge={hedge_prob:.2f}, "
                        f"cap={cap_prob:.2f}, theater={theater_prob:.2f})."
                    ),
                    interview_question=question_text,
                    rescue_objective=(
                        f"Review and modernize {target['path']}:{target['start_line']}"
                        if not is_sec and (is_hedge or is_cap or is_theater)
                        else ""
                    ),
                    confidence=round(top_conf, 4),
                    evaluator_source=model_label,
                    jev_call_id=str(call_id) if call_id is not None else None,
                )
            )

        return judgments, receipts


def load_council_verdicts(path: str | Path) -> list[SemanticJudgment]:
    """Load and validate semantic verdicts JSON produced by ``/exorcise`` council."""
    verdict_path = Path(path)
    if not verdict_path.is_file():
        raise ValueError(f"Council verdicts file not found: {verdict_path}")
    try:
        raw_text = verdict_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed council verdicts JSON ({verdict_path}): {exc}") from exc

    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, Mapping) and isinstance(payload.get("judgments"), list):
        items = payload["judgments"]
    else:
        raise ValueError(
            "Council verdicts JSON must be either a list of judgments or "
            '{"judgments": [...]}'
        )

    return [SemanticJudgment.from_mapping(item) for item in items]


def _slug_for_path(rel_path: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", rel_path).strip("-").lower()
    return slug[:32] or "repo"


def classify_three_buckets(
    judgments: Sequence[SemanticJudgment],
    evidence: EvidencePacket,
    *,
    include_non_rule_docs: bool = False,
) -> dict[str, Any]:
    """Classify semantic judgments into fail-closed Buckets A, B, and C."""
    bucket_a: list[dict[str, Any]] = []
    bucket_b: list[dict[str, Any]] = []
    rescue_groups: dict[str, list[SemanticJudgment]] = {}
    demon_counts: dict[str, int] = {axis: 0 for axis in _DEMON_AXES}
    erosion_summaries: list[dict[str, Any]] = []

    for j in judgments:
        if j.intent_erosion_summary:
            erosion_summaries.append(
                {
                    "judgment_id": j.judgment_id,
                    "path": j.path,
                    "start_line": j.start_line,
                    "summary": j.intent_erosion_summary,
                }
            )

        # Fail-closed Bucket A protection: security invariants NEVER enter Bucket B.
        if j.is_real_security_invariant or j.security_invariant_confidence >= 0.50:
            bucket_a.append(
                {
                    "bucket": BUCKET_KEEP_REAL_INVARIANT,
                    "protected": True,
                    "path": j.path,
                    "start_line": j.start_line,
                    "end_line": j.end_line,
                    "excerpt": j.excerpt,
                    "rationale": j.rationale,
                    "judgment_id": j.judgment_id,
                    "security_invariant_confidence": j.security_invariant_confidence,
                }
            )
            continue

        demon_axes = [axis for axis in _DEMON_AXES if bool(getattr(j, axis))]
        if demon_axes:
            # Exclude non-rule project documentation/vision prose (e.g. README.md,
            # docs/VISION.md) from Bucket B rule-slop classification unless explicitly opted in.
            if (
                j.source_kind == "instruction_unit"
                and not include_non_rule_docs
                and not _is_compostable_rule_doc(j.path)
            ):
                continue
            for axis in demon_axes:
                demon_counts[axis] += 1
            default_q = (
                f"Should we archive and remove the {', '.join(demon_axes)} item at "
                f"{j.path}:{j.start_line}?"
            )
            bucket_b.append(
                {
                    "bucket": BUCKET_CHALLENGE_SUSPECT_DEMON,
                    "demon_axes": demon_axes,
                    "path": j.path,
                    "start_line": j.start_line,
                    "end_line": j.end_line,
                    "excerpt": j.excerpt,
                    "question": j.interview_question or default_q,
                    "rationale": j.rationale,
                    "judgment_id": j.judgment_id,
                    "compost_candidate": (
                        j.source_kind == "instruction_unit"
                        and (include_non_rule_docs or _is_compostable_rule_doc(j.path))
                    ),
                }
            )

        if j.rescue_objective or demon_axes or j.intent_erosion_summary:
            rescue_groups.setdefault(j.path, []).append(j)

    bucket_c: list[dict[str, Any]] = []
    for idx, (rel_path, group) in enumerate(sorted(rescue_groups.items()), start=1):
        evidence_refs = [f"{j.path}:{j.start_line}" for j in group]
        objectives = [
            j.rescue_objective.strip() for j in group if j.rescue_objective.strip()
        ]
        if objectives:
            objective_text = "; ".join(dict.fromkeys(objectives))
        else:
            objective_text = (
                f"Address {len(group)} reviewed finding(s) in {rel_path} "
                "without touching protected Bucket A invariants."
            )
        bucket_c.append(
            {
                "bucket": BUCKET_DISJOINT_RESCUE_PLAN,
                "lane_id": f"rescue-{idx:02d}-{_slug_for_path(rel_path)}",
                "title": f"Rescue {rel_path}",
                "owned_globs": [rel_path],
                "objective": objective_text,
                "evidence_refs": evidence_refs,
                "honesty_ladder_proof": (
                    "Run targeted verification tests/commands and attach exit-0 "
                    "receipts before merge."
                ),
                "parallelism": "unlimited",
            }
        )

    origin_signals: list[str] = []
    for c in evidence.git_archaeology.earliest_commits:
        subj = str(c.get("subject", "")).strip()
        if subj:
            origin_signals.append(subj)
    if evidence.git_archaeology.readme_origin_snapshot:
        first_line = next(
            (
                ln.strip()
                for ln in evidence.git_archaeology.readme_origin_snapshot.splitlines()
                if ln.strip()
            ),
            "",
        )
        if first_line:
            origin_signals.append(f"README origin: {first_line[:160]}")

    uncapped_prompts = [
        f"Restore original ambition at {item['path']}:{item['start_line']}: {item['summary']}"
        for item in erosion_summaries
    ]
    if not uncapped_prompts and bucket_c:
        uncapped_prompts = [
            f"Execute lane {lane['lane_id']} ({', '.join(lane['owned_globs'])}): {lane['objective']}"
            for lane in bucket_c
        ]

    return {
        "bucket_a_protected_invariants": tuple(bucket_a),
        "bucket_b_challenge_questions": tuple(bucket_b),
        "bucket_c_rescue_plan": tuple(bucket_c),
        "demon_counts_by_axis": demon_counts,
        "intent_erosion_report": {
            "original_vision_signals": origin_signals,
            "erosion_summaries": erosion_summaries,
            "uncapped_vision_prompts": uncapped_prompts,
        },
    }


def _compute_exorcism_score(
    *,
    evaluation_mode: str,
    bucket_b_count: int,
    bucket_c_lanes: int,
    erosion_count: int,
    jev_total_outage: bool,
    jev_partial_failure: bool = False,
) -> int | None:
    if (
        evaluation_mode == EVALUATION_MODE_HARVEST_ONLY
        or jev_total_outage
        or jev_partial_failure
    ):
        return None
    if bucket_b_count == 0 and bucket_c_lanes == 0 and erosion_count == 0:
        return 100
    penalty = bucket_b_count * 12 + bucket_c_lanes * 8 + erosion_count * 5
    return max(0, min(100, 100 - penalty))


def _coerce_judgment(item: SemanticJudgment | Mapping[str, Any]) -> SemanticJudgment:
    if isinstance(item, SemanticJudgment):
        return item
    return SemanticJudgment.from_mapping(item)


def evaluate_evidence_with_intelligence(
    evidence: EvidencePacket,
    *,
    evaluator: Any | None = None,
    live_jev: bool = False,
    council_verdicts: Sequence[SemanticJudgment | Mapping[str, Any]] | None = None,
    jev_model: str = DEFAULT_JEV_MODEL,
    receipts_path: str | Path | None = None,
    include_non_rule_docs: bool = False,
) -> ExorcismAssessment:
    """Evaluate harvested evidence using Intelligence or return honest harvest-only mode."""
    judgments_list: list[SemanticJudgment] = []
    receipts_list: list[dict[str, Any]] = []
    jev_total_outage = False
    jev_total_targets = 0
    jev_ok_count = 0
    jev_failed_count = 0
    jev_coverage_ratio: float | None = None
    jev_circuit_breaker_tripped = False
    jev_aborted_reason: str | None = None

    if evaluator is not None:
        mode = EVALUATION_MODE_CUSTOM_EVALUATOR
        raw_out = evaluator(evidence)
        judgments_list = [_coerce_judgment(item) for item in raw_out]
    elif council_verdicts is not None:
        mode = EVALUATION_MODE_COUNCIL_VERDICTS
        judgments_list = [_coerce_judgment(item) for item in council_verdicts]
    elif live_jev:
        mode = EVALUATION_MODE_JEV_LIVE
        jev_eval = JevSemanticEvaluator(model=jev_model, receipts_path=receipts_path)
        judgments_list, receipts_list = jev_eval.evaluate(evidence)
        jev_total_targets = int(jev_eval.last_total_targets)
        jev_ok_count = sum(1 for r in receipts_list if r.get("status") == "ok")
        jev_failed_count = max(0, jev_total_targets - jev_ok_count)
        jev_coverage_ratio = (
            round(jev_ok_count / jev_total_targets, 4)
            if jev_total_targets > 0
            else 1.0
        )
        jev_circuit_breaker_tripped = bool(jev_eval.last_circuit_breaker_tripped)
        jev_aborted_reason = jev_eval.last_aborted_reason
        if (
            not judgments_list
            and receipts_list
            and all(r.get("status") != "ok" for r in receipts_list)
        ):
            jev_total_outage = True
    else:
        mode = EVALUATION_MODE_HARVEST_ONLY

    if mode == EVALUATION_MODE_HARVEST_ONLY:
        empty_demon_counts = {axis: 0 for axis in _DEMON_AXES}
        empty_erosion = {
            "original_vision_signals": [
                str(c.get("subject", "")).strip()
                for c in evidence.git_archaeology.earliest_commits
                if str(c.get("subject", "")).strip()
            ],
            "erosion_summaries": [],
            "uncapped_vision_prompts": [],
        }
        summary = {
            "evaluation_mode": mode,
            "total_judgments": 0,
            "bucket_a_count": 0,
            "bucket_b_count": 0,
            "bucket_c_lanes": 0,
            "demon_counts_by_axis": empty_demon_counts,
            "exorcism_score": None,
            "protected_invariants_intact": True,
            "jev_total_targets": 0,
            "jev_ok_count": 0,
            "jev_failed_count": 0,
            "jev_coverage_ratio": None,
        }
        return ExorcismAssessment(
            schema_version=SCHEMA_VERSION,
            repo_root=evidence.repo_root,
            repo_name=evidence.repo_name,
            evaluation_mode=mode,
            evidence=evidence,
            judgments=(),
            bucket_a_protected_invariants=(),
            bucket_b_challenge_questions=(),
            bucket_c_rescue_plan=(),
            intent_erosion_report=empty_erosion,
            exorcism_score=None,
            jev_receipts=(),
            summary=summary,
        )

    classified = classify_three_buckets(
        judgments_list, evidence, include_non_rule_docs=include_non_rule_docs
    )
    bucket_a = classified["bucket_a_protected_invariants"]
    bucket_b = classified["bucket_b_challenge_questions"]
    bucket_c = classified["bucket_c_rescue_plan"]
    erosion_report = classified["intent_erosion_report"]
    demon_counts = classified["demon_counts_by_axis"]

    jev_partial_failure = mode == EVALUATION_MODE_JEV_LIVE and jev_failed_count > 0
    score = _compute_exorcism_score(
        evaluation_mode=mode,
        bucket_b_count=len(bucket_b),
        bucket_c_lanes=len(bucket_c),
        erosion_count=len(erosion_report["erosion_summaries"]),
        jev_total_outage=jev_total_outage,
        jev_partial_failure=jev_partial_failure,
    )

    summary = {
        "evaluation_mode": mode,
        "total_judgments": len(judgments_list),
        "bucket_a_count": len(bucket_a),
        "bucket_b_count": len(bucket_b),
        "bucket_c_lanes": len(bucket_c),
        "demon_counts_by_axis": demon_counts,
        "exorcism_score": score,
        "protected_invariants_intact": True,
        "jev_total_targets": jev_total_targets,
        "jev_ok_count": jev_ok_count,
        "jev_failed_count": jev_failed_count,
        "jev_coverage_ratio": jev_coverage_ratio,
        "jev_partial_failure": jev_partial_failure,
        "jev_circuit_breaker_tripped": jev_circuit_breaker_tripped,
        "jev_aborted_reason": jev_aborted_reason,
    }

    return ExorcismAssessment(
        schema_version=SCHEMA_VERSION,
        repo_root=evidence.repo_root,
        repo_name=evidence.repo_name,
        evaluation_mode=mode,
        evidence=evidence,
        judgments=tuple(judgments_list),
        bucket_a_protected_invariants=bucket_a,
        bucket_b_challenge_questions=bucket_b,
        bucket_c_rescue_plan=bucket_c,
        intent_erosion_report=erosion_report,
        exorcism_score=score,
        jev_receipts=tuple(receipts_list),
        summary=summary,
    )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def apply_lossless_compost(
    repo_root: str | Path,
    assessment: ExorcismAssessment,
    *,
    dry_run: bool = True,
    archive_root: str | Path | None = None,
    confirmed_judgment_ids: Sequence[str] | None = None,
    timestamp: str | None = None,
    include_non_rule_docs: bool = False,
) -> CompostResult:
    """Losslessly archive and distill confirmed Bucket B lines while protecting Bucket A."""
    if assessment.evaluation_mode == EVALUATION_MODE_HARVEST_ONLY:
        raise ValueError(
            "Refusing to apply compost in harvest_only_awaiting_intelligence mode. "
            "Run Intelligence evaluation (--live-jev or --council-verdicts) first."
        )

    root = Path(repo_root).resolve()
    arch_base = (
        Path(archive_root).resolve()
        if archive_root is not None
        else (root / DEFAULT_ARCHIVE_REL_DIR)
    )
    ts = timestamp or _utc_timestamp_slug()
    run_archive_dir = arch_base / ts
    manifest_file = run_archive_dir / "archive_manifest.json"

    confirmed_set = (
        set(confirmed_judgment_ids) if confirmed_judgment_ids is not None else None
    )

    protected_by_file: dict[str, list[dict[str, Any]]] = {}
    protected_lines_by_file: dict[str, set[int]] = {}
    for item in assessment.bucket_a_protected_invariants:
        rel = str(item["path"]).replace("\\", "/")
        protected_by_file.setdefault(rel, []).append(item)
        line_set = protected_lines_by_file.setdefault(rel, set())
        start_ln = int(item.get("start_line", 1))
        end_ln = int(item.get("end_line", start_ln))
        for ln in range(start_ln, end_ln + 1):
            line_set.add(ln)

    targets_by_file: dict[str, list[dict[str, Any]]] = {}
    for item in assessment.bucket_b_challenge_questions:
        if not item.get("compost_candidate"):
            continue
        jid = str(item.get("judgment_id", ""))
        if confirmed_set is not None and jid not in confirmed_set:
            continue
        rel = str(item["path"]).replace("\\", "/")
        if not include_non_rule_docs and not _is_compostable_rule_doc(rel):
            continue
        targets_by_file.setdefault(rel, []).append(item)

    if not targets_by_file:
        return CompostResult(
            applied=not dry_run,
            dry_run=dry_run,
            archive_dir=None,
            manifest_path=None,
            archived_files=(),
            distilled_files=(),
            protected_invariants_verified=True,
        )

    # Pre-compute planned backups and distilled outputs before touching disk.
    originals: dict[str, bytes] = {}
    planned_new_bytes: dict[str, bytes] = {}
    archived_records: list[dict[str, Any]] = []
    distilled_records: list[dict[str, Any]] = []

    for rel in sorted(targets_by_file.keys()):
        target_path = (root / rel).resolve()
        try:
            target_path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Compost target escapes repo root: {rel}") from exc
        if not target_path.is_file():
            continue

        raw_bytes = target_path.read_bytes()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        orig_lines = raw_text.splitlines(keepends=True)

        prot_lines = set(protected_lines_by_file.get(rel, set()))
        if rel.lower().endswith((".md", ".mdc")):
            # Preserve the document's top-level H1 heading (# ...) during distillation.
            for line_no, ln in enumerate(orig_lines, start=1):
                stripped = ln.strip()
                if not stripped:
                    continue
                m = _MARKDOWN_HEADING_RE.match(stripped)
                if m and len(m.group(1)) == 1:
                    prot_lines.add(line_no)
                break
        remove_lines: set[int] = set()
        composted_units = 0
        for item in targets_by_file[rel]:
            start_ln = int(item.get("start_line", 1))
            end_ln = int(item.get("end_line", start_ln))
            candidate_range = set(range(start_ln, end_ln + 1)) - prot_lines
            if candidate_range:
                remove_lines.update(candidate_range)
                composted_units += 1

        if not remove_lines:
            continue

        originals[rel] = raw_bytes
        new_lines = [
            ln
            for idx, ln in enumerate(orig_lines, start=1)
            if idx not in remove_lines
        ]
        if rel.lower().endswith((".md", ".mdc")):
            new_lines = _prune_empty_markdown_headings(new_lines)
        new_bytes = "".join(new_lines).encode("utf-8")
        planned_new_bytes[rel] = new_bytes

        arch_dest = run_archive_dir / rel
        archived_records.append(
            {
                "original_path": rel,
                "archive_path": str(arch_dest),
                "sha256": _sha256_bytes(raw_bytes),
                "byte_size": len(raw_bytes),
            }
        )
        distilled_records.append(
            {
                "path": rel,
                "preserved_invariants_count": len(protected_by_file.get(rel, ())),
                "composted_units_count": composted_units,
                "sha256": _sha256_bytes(new_bytes),
            }
        )

    if dry_run:
        return CompostResult(
            applied=False,
            dry_run=True,
            archive_dir=str(run_archive_dir) if archived_records else None,
            manifest_path=str(manifest_file) if archived_records else None,
            archived_files=tuple(archived_records),
            distilled_files=tuple(distilled_records),
            protected_invariants_verified=True,
        )

    if not originals:
        return CompostResult(
            applied=True,
            dry_run=False,
            archive_dir=None,
            manifest_path=None,
            archived_files=(),
            distilled_files=(),
            protected_invariants_verified=True,
        )

    # Step 1: Write byte-for-byte backups and SHA-256 manifest BEFORE any edits.
    run_archive_dir.mkdir(parents=True, exist_ok=True)
    for rel, raw_bytes in originals.items():
        arch_dest = run_archive_dir / rel
        arch_dest.parent.mkdir(parents=True, exist_ok=True)
        arch_dest.write_bytes(raw_bytes)

    manifest_payload = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "timestamp": ts,
        "evaluation_mode": assessment.evaluation_mode,
        "archived_files": archived_records,
    }
    manifest_file.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )

    # Step 2: Apply distillations and verify EVERY Bucket A excerpt remains intact.
    modified_rels: list[str] = []
    try:
        for rel, new_bytes in planned_new_bytes.items():
            target_path = (root / rel).resolve()
            _atomic_write_bytes(target_path, new_bytes)
            modified_rels.append(rel)

            written_text = target_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            for inv in protected_by_file.get(rel, ()):
                excerpt = str(inv.get("excerpt", "")).replace("\r\n", "\n").strip()
                if excerpt and excerpt not in written_text:
                    raise RuntimeError(
                        f"Protected Bucket A invariant {inv.get('judgment_id')} "
                        f"missing from {rel} after distillation; rolling back."
                    )
    except Exception as exc:
        for mrel in modified_rels:
            restore_path = (root / mrel).resolve()
            _atomic_write_bytes(restore_path, originals[mrel])
        try:
            manifest_payload["rolled_back"] = True
            manifest_payload["rollback_reason"] = f"{type(exc).__name__}: {exc}"
            manifest_payload["rolled_back_files"] = list(modified_rels)
            manifest_file.write_text(
                json.dumps(manifest_payload, indent=2, sort_keys=False) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        raise

    return CompostResult(
        applied=True,
        dry_run=False,
        archive_dir=str(run_archive_dir),
        manifest_path=str(manifest_file),
        archived_files=tuple(archived_records),
        distilled_files=tuple(distilled_records),
        protected_invariants_verified=True,
    )


def _run_modularize_plan(
    repo_root: Path,
    *,
    targets: Sequence[str] | None = None,
    dry_run: bool = True,
    top_n: int = 3,
) -> dict[str, Any]:
    """Run the polyglot Amdahl Contention Radar and Strangler-Fig planner."""
    try:
        from fractalpus.architect.strangler_planner import modularize_repo
    except ImportError as exc:
        raise RuntimeError(
            f"fractalpus.architect.strangler_planner is unavailable: {exc}"
        ) from exc
    return modularize_repo(
        repo_root,
        targets=list(targets) if targets else None,
        dry_run=dry_run,
        top_n=top_n,
    )


def render_exorcism_report_markdown(
    assessment: ExorcismAssessment,
    *,
    compost_result: CompostResult | None = None,
    modularize_plan: dict[str, Any] | None = None,
) -> str:
    """Render a human-readable Markdown exorcism report."""
    ev = assessment.evidence
    stats = ev.stats
    score_label = (
        f"{assessment.exorcism_score}/100"
        if assessment.exorcism_score is not None
        else (
            "N/A (partial Jev failure — incomplete coverage)"
            if assessment.summary.get("jev_partial_failure")
            else "N/A (awaiting Intelligence evaluation)"
        )
    )

    lines: list[str] = [
        f"# Exorcism Report — `{assessment.repo_name}`",
        "",
        f"- **Schema Version:** `{assessment.schema_version}`",
        f"- **Evaluation Mode:** `{assessment.evaluation_mode}`",
        f"- **Exorcism Health Score:** {score_label}",
        f"- **Harvested UTC:** `{ev.harvested_utc}`",
        f"- **Repository Root:** `{assessment.repo_root}`",
        "",
        "## Harvested Neutral Evidence Summary",
        "",
        "| Metric | Count |",
        "| :--- | ---: |",
        f"| Scanned files | {stats.get('scanned_file_count', 0)} |",
        f"| File scan truncated | {stats.get('file_scan_truncated', False)} (max_files={stats.get('max_files')}) |",
        f"| Instruction / README / architecture docs | {stats.get('instruction_doc_count', 0)} |",
        f"| Instruction candidate units | {stats.get('instruction_unit_count', 0)} |",
        f"| Truncated oversized docs | {stats.get('truncated_doc_count', 0)} |",
        f"| Unparseable Python files | {stats.get('unparseable_py_file_count', 0)} |",
        f"| Earliest commits | {stats.get('earliest_commit_count', 0)} |",
        f"| Recent commits | {stats.get('recent_commit_count', 0)} |",
        f"| TODO/FIXME/HACK/XXX comments | {stats.get('todo_comment_count', 0)} |",
        f"| `NotImplementedError` raises | {stats.get('not_implemented_count', 0)} |",
        f"| Empty function bodies | {stats.get('empty_body_count', 0)} |",
        f"| Silent `except` blocks | {stats.get('silent_except_count', 0)} |",
        f"| Hardcoded numeric constants | {stats.get('hardcoded_numeric_count', 0)} |",
        f"| Silent clamping patterns | {stats.get('silent_clamping_count', 0)} |",
        f"| Dict-literal return functions | {stats.get('stub_like_return_dict_count', 0)} |",
        f"| Test files analyzed | {stats.get('test_file_count', 0)} |",
        f"| Unreferenced non-test Python modules | {stats.get('unreferenced_module_count', 0)} |",
        "",
    ]

    if assessment.evaluation_mode == EVALUATION_MODE_HARVEST_ONLY:
        lines.extend(
            [
                "## Awaiting Semantic Intelligence",
                "",
                "No semantic verdicts or health score were fabricated in harvest-only mode. "
                "Re-run with `--live-jev` (hosted `jev-1.16.0`) or `--council-verdicts <path>` "
                "from the `/exorcise` AI Exorcism Council.",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "## Bucket A — Protected Real Invariants (`KEEP_REAL_INVARIANT`)",
                "",
            ]
        )
        if assessment.bucket_a_protected_invariants:
            for item in assessment.bucket_a_protected_invariants:
                lines.append(
                    f"- **`{item['path']}:{item['start_line']}-{item['end_line']}`** "
                    f"(confidence `{item.get('security_invariant_confidence', 0.0):.2f}`): "
                    f"{item.get('excerpt', '').strip()}"
                )
        else:
            lines.append("- None identified.")
        lines.append("")

        lines.extend(
            [
                "## Bucket B — Suspect Demons to Challenge (`CHALLENGE_SUSPECT_DEMON`)",
                "",
            ]
        )
        if assessment.bucket_b_challenge_questions:
            for item in assessment.bucket_b_challenge_questions:
                axes = ", ".join(item.get("demon_axes", ()))
                lines.append(
                    f"- **`{item['path']}:{item['start_line']}-{item['end_line']}`** "
                    f"[{axes}] — {item.get('question', '')}"
                )
        else:
            lines.append("- None identified (clean!).")
        lines.append("")

        lines.extend(
            [
                "## Bucket C — Disjoint Rescue Plan (`DISJOINT_RESCUE_PLAN`)",
                "",
            ]
        )
        if assessment.bucket_c_rescue_plan:
            for lane in assessment.bucket_c_rescue_plan:
                globs = ", ".join(f"`{g}`" for g in lane.get("owned_globs", ()))
                lines.append(
                    f"- **`{lane['lane_id']}`** ({globs}, parallelism=`{lane.get('parallelism', 'unlimited')}`): "
                    f"{lane.get('objective', '')}"
                )
        else:
            lines.append("- No rescue lanes required.")
        lines.append("")

        erosion = assessment.intent_erosion_report
        erosion_items = erosion.get("erosion_summaries", ())
        lines.extend(["## Intent Erosion Report", ""])
        if erosion_items:
            for entry in erosion_items:
                lines.append(
                    f"- **`{entry['path']}:{entry['start_line']}`**: {entry['summary']}"
                )
        else:
            lines.append("- No intent erosion findings recorded.")
        lines.append("")

    if compost_result is not None:
        lines.extend(
            [
                "## Lossless Compost Result",
                "",
                f"- **Applied:** `{compost_result.applied}`",
                f"- **Dry Run:** `{compost_result.dry_run}`",
                f"- **Protected Invariants Verified:** `{compost_result.protected_invariants_verified}`",
                f"- **Archive Dir:** `{compost_result.archive_dir or 'none'}`",
                f"- **Manifest Path:** `{compost_result.manifest_path or 'none'}`",
                f"- **Archived Files:** {len(compost_result.archived_files)}",
                f"- **Distilled Files:** {len(compost_result.distilled_files)}",
                "",
            ]
        )

    if modularize_plan is not None:
        lines.extend(
            [
                "## Modularization Plan (Strangler-Fig Cellular Splits)",
                "",
                f"- **Swarm Parallelism Score:** `{modularize_plan.get('swarm_parallelism_score')}`",
                f"- **Dry Run:** `{modularize_plan.get('dry_run')}`",
            ]
        )
        blocked_reason = modularize_plan.get("blocked_reason")
        if blocked_reason:
            lines.append(f"- **Blocked Reason:** {blocked_reason}")
        lines.append("")

        lines.extend(["### Top Monolith Locks", ""])
        top_locks = modularize_plan.get("top_locks") or ()
        if top_locks:
            for lock in top_locks:
                if isinstance(lock, Mapping):
                    lock_path = lock.get("path") or lock.get("file") or "<unknown>"
                    details: list[str] = []
                    if lock.get("score") is not None:
                        details.append(f"score={lock['score']}")
                    if lock.get("lines") is not None:
                        details.append(f"lines={lock['lines']}")
                    if lock.get("contention_score") is not None:
                        details.append(f"contention_score={lock['contention_score']}")
                    suffix = f" ({', '.join(details)})" if details else ""
                    lines.append(f"- **`{lock_path}`**{suffix}")
                else:
                    lines.append(f"- {lock}")
        else:
            lines.append("- None identified.")
        lines.append("")

        lines.extend(["### Proposed Strangler-Fig Plans", ""])
        plans = modularize_plan.get("plans") or ()
        if plans:
            format_plan_markdown = None
            try:
                from fractalpus.architect.strangler_planner import (
                    format_plan_markdown as _format_plan_markdown,
                )

                format_plan_markdown = _format_plan_markdown
            except ImportError:
                format_plan_markdown = None

            for plan in plans:
                rendered_plan: str | None = None
                if format_plan_markdown is not None and isinstance(plan, Mapping):
                    try:
                        rendered_plan = format_plan_markdown(plan)
                    except Exception:
                        rendered_plan = None
                if rendered_plan:
                    lines.append(rendered_plan)
                    lines.append("")
                elif isinstance(plan, Mapping):
                    target = plan.get("target") or plan.get("path") or plan.get("file") or "<unknown>"
                    summary = plan.get("summary") or plan.get("status") or ""
                    suffix = f": {summary}" if summary else ""
                    lines.append(f"- **`{target}`**{suffix}")
                else:
                    lines.append(f"- {plan}")
            if lines and lines[-1] != "":
                lines.append("")
        else:
            lines.append("- No plans generated.")
            lines.append("")

    return "\n".join(lines)


class _NonExitingArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise ValueError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _NonExitingArgumentParser(
        prog="python -m fractalpus.exorcist",
        description="AI-Native Brownfield Repo Exorcism Engine",
    )
    parser.add_argument("--repo", default=".", help="Target repository root path.")
    parser.add_argument(
        "--harvest",
        action="store_true",
        help="Explicit harvest-only mode (default when no intelligence flag is set).",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        help="Evaluate harvested evidence via hosted jev-1.16.0.",
    )
    parser.add_argument(
        "--jev-model",
        default=DEFAULT_JEV_MODEL,
        help=f"Jev model id (default: {DEFAULT_JEV_MODEL}).",
    )
    parser.add_argument(
        "--receipts-path",
        default=None,
        help="Optional Jev receipt ledger JSONL path.",
    )
    parser.add_argument(
        "--council-verdicts",
        default=None,
        help="Path to semantic verdicts JSON produced by /exorcise AI council.",
    )
    parser.add_argument(
        "--report-out",
        default=None,
        help="Write Markdown exorcism report to PATH.",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Write full JSON assessment report to PATH.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON assessment report to stdout.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Optional cap on scanned files (default: unbounded).",
    )
    parser.add_argument(
        "--max-doc-chars",
        type=int,
        default=200_000,
        help="Max characters read per doc/non-Python file (default: 200000).",
    )
    parser.add_argument(
        "--apply-compost",
        action="store_true",
        help="Losslessly archive and distill confirmed Bucket B targets.",
    )
    parser.add_argument(
        "--confirmed-id",
        action="append",
        default=None,
        help="Explicitly confirmed Bucket B judgment_id to compost (repeatable).",
    )
    parser.add_argument(
        "--confirmed-ids-file",
        default=None,
        help="File containing confirmed Bucket B judgment_ids (JSON list/dict or newline-separated).",
    )
    parser.add_argument(
        "--yes-all-bucket-b",
        action="store_true",
        help="Explicitly confirm composting ALL Bucket B compost_candidate items.",
    )
    parser.add_argument(
        "--include-readme",
        "--compost-non-rule-docs",
        dest="include_non_rule_docs",
        action="store_true",
        help=(
            "Opt in to composting non-rule project docs (e.g. README.md, docs/*.md). "
            "By default only agent rule/instruction/policy docs are composted."
        ),
    )
    parser.add_argument(
        "--archive-dir",
        default=None,
        help=f"Override archive root (default: <repo>/{DEFAULT_ARCHIVE_REL_DIR}).",
    )
    parser.add_argument(
        "--modularize",
        action="store_true",
        help="Run the polyglot Amdahl Contention Radar and Strangler-Fig cellular split planner for monolith god-files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview modularization without writing files.",
    )
    parser.add_argument(
        "--modularize-top-n",
        type=int,
        default=3,
        help="Number of top monolith lock files to generate Strangler-Fig plans for (default: 3).",
    )
    parser.add_argument(
        "--modularize-target",
        action="append",
        default=None,
        help="Optional explicit target file(s) to plan for modularization (repeatable).",
    )
    parser.add_argument(
        "--council-manifest-out",
        default=None,
        help="Emit a Fractalpus bus launch manifest JSON and 4 per-investigator council briefs.",
    )
    parser.add_argument(
        "--council-briefs-dir",
        default=None,
        help="Directory for per-investigator council brief .md files (default: sibling briefs/ next to manifest).",
    )
    parser.add_argument(
        "--parent-cid",
        default=None,
        help="Optional parent conversation ID to embed in the emitted council bus manifest.",
    )
    parser.add_argument(
        "--council-level",
        choices=["L1", "L2"],
        default="L1",
        help="Org level for emitted council investigator conversations (default: L1).",
    )
    parser.add_argument(
        "--council-no-gh-issue",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Allow read-only council scouts without requiring a GitHub issue (default: True).",
    )
    return parser


def _load_confirmed_ids_file(path_str: str) -> list[str]:
    p = Path(path_str)
    if not p.is_file():
        raise ValueError(f"Confirmed IDs file not found: {p}")
    raw = p.read_text(encoding="utf-8")
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped.startswith("[") or stripped.startswith("{"):
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
        if isinstance(parsed, Mapping) and isinstance(parsed.get("confirmed_ids"), list):
            return [str(x).strip() for x in parsed["confirmed_ids"] if str(x).strip()]
        raise ValueError(
            'Confirmed IDs JSON must be a list of strings or {"confirmed_ids": [...]}'
        )
    return [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _count_ops_path_hits(assessment: ExorcismAssessment) -> int:
    """Count any harvested or classified paths that live inside ``.ops/``."""
    hits = 0
    seen: set[str] = set()

    def _check(raw_path: Any) -> None:
        nonlocal hits
        p = str(raw_path or "").replace("\\", "/").lstrip("./")
        if not p:
            return
        if p == ".ops" or p.startswith(".ops/"):
            if p not in seen:
                seen.add(p)
                hits += 1

    for doc in assessment.evidence.instruction_docs:
        _check(doc.path)
    inv = assessment.evidence.structural_inventory
    for group in (
        inv.not_implemented_raises,
        inv.empty_bodies,
        inv.silent_except_blocks,
        inv.hardcoded_numeric_constants,
        inv.stub_like_return_dicts,
        inv.test_file_ratios,
        inv.silent_clamping_patterns,
    ):
        for item in group:
            _check(item.get("path"))
    for mod in inv.unreferenced_modules:
        _check(mod.get("path") if isinstance(mod, Mapping) else mod)
    for item in assessment.bucket_a_protected_invariants:
        _check(item.get("path"))
    for item in assessment.bucket_b_challenge_questions:
        _check(item.get("path"))
    return hits


_COUNCIL_INVESTIGATOR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("rule_archaeologist", "researcher", "Exorcise Council: Rule Archaeologist"),
    ("vision_detective", "researcher", "Exorcise Council: Vision Detective"),
    ("theater_surgeon", "researcher", "Exorcise Council: Theater Surgeon"),
    ("dual_blade_skeptic", "skeptic", "Exorcise Council: Dual-Blade Skeptic"),
)


def _format_council_brief(
    slot: str,
    title: str,
    packet: Mapping[str, Any],
    *,
    repo_root: Path,
    output_dir: Path,
    evidence_json_path: Path | None,
) -> str:
    focus = str(packet.get("focus", "")).strip()
    evidence_ref = (
        str(evidence_json_path.resolve())
        if evidence_json_path is not None
        else "(run with --json-out to persist full evidence packet)"
    )
    summary_lines: list[str] = []
    if slot == "rule_archaeologist":
        summary_lines.append(
            f"- Core instruction docs: {len(packet.get('instruction_doc_paths') or [])} "
            f"({packet.get('unit_count', 0)} units)"
        )
        summary_lines.append(
            f"- Bulk reference docs indexed: {packet.get('reference_doc_count', 0)}"
        )
        for p in (packet.get("instruction_doc_paths") or [])[:15]:
            summary_lines.append(f"  - `{p}`")
    elif slot == "vision_detective":
        summary_lines.append(f"- Git repo: `{packet.get('is_git_repo', False)}`")
        summary_lines.append(
            f"- Earliest commits: {len(packet.get('earliest_commits') or [])}, "
            f"Recent commits: {len(packet.get('recent_commits') or [])}, "
            f"Abandoned branches: {len(packet.get('abandoned_branches') or [])}"
        )
    elif slot == "theater_surgeon":
        summary_lines.append(
            f"- NotImplemented raises: {len(packet.get('not_implemented_raises') or [])}, "
            f"Empty bodies: {len(packet.get('empty_bodies') or [])}, "
            f"Silent excepts: {len(packet.get('silent_except_blocks') or [])}"
        )
        summary_lines.append(
            f"- Stub return dicts: {len(packet.get('stub_like_return_dicts') or [])}, "
            f"TODO comments: {len(packet.get('todo_comments') or [])}, "
            f"Unreferenced modules: {len(packet.get('unreferenced_modules') or [])}"
        )
    else:
        summary_lines.append(
            f"- Hardcoded numeric constants: {len(packet.get('hardcoded_numeric_constants') or [])}, "
            f"Silent clamping patterns: {len(packet.get('silent_clamping_patterns') or [])}, "
            f"Test file ratios: {len(packet.get('test_file_ratios') or [])}"
        )

    summary_block = "\n".join(summary_lines)
    return (
        f"# {title}\n\n"
        f"- **Repository:** `{repo_root.resolve()}`\n"
        f"- **Investigator Slot:** `{slot}`\n"
        f"- **Evidence Packet:** `{evidence_ref}`\n"
        f"- **Output Directory:** `{output_dir}`\n\n"
        f"## Mission Focus\n{focus}\n\n"
        f"## Harvested Evidence Snapshot\n{summary_block}\n\n"
        "## Required `SemanticJudgment` JSON Output Contract\n"
        "Produce a JSON list of `SemanticJudgment` objects (in `verdicts.json` inside your output directory) "
        "where each object contains:\n"
        "```json\n"
        "{\n"
        '  "judgment_id": "unique-id",\n'
        '  "source_kind": "instruction_unit | structural_fact | git_vision_delta | test_ratio | unreferenced_module",\n'
        '  "path": "relative/posix/path",\n'
        '  "start_line": 1,\n'
        '  "end_line": 1,\n'
        '  "excerpt": "exact line-anchored excerpt",\n'
        '  "is_real_security_invariant": false,\n'
        '  "security_invariant_confidence": 0.0,\n'
        '  "is_laundered_hedge": false,\n'
        '  "is_unjustified_ai_cap": false,\n'
        '  "is_bureaucratic_theater": false,\n'
        '  "intent_erosion_summary": "",\n'
        '  "rationale": "evidence-backed reasoning",\n'
        '  "interview_question": "question for human if Bucket B",\n'
        '  "rescue_objective": "concrete rescue action if Bucket C",\n'
        '  "confidence": 0.85,\n'
        f'  "evaluator_source": "council:{slot}"\n'
        "}\n"
        "```\n\n"
        "## Deliverables & Completion Protocol\n"
        f"1. Read-only investigation: do NOT mutate source files in `{repo_root.resolve()}`.\n"
        f"2. Write `{output_dir / 'deliverable.md'}` with your findings and `verdicts.json` with your `SemanticJudgment` list.\n"
        f"3. Write `{output_dir / 'DONE.json'}` with `{{\"status\": \"done\", \"slot\": \"{slot}\", \"deliverable\": \"deliverable.md\"}}` when complete.\n"
    )


def emit_council_manifest(
    repo_root: Path,
    evidence: EvidencePacket,
    manifest_out: str | Path,
    *,
    briefs_dir: str | Path | None = None,
    parent_cid: str | None = None,
    council_level: str = "L1",
    no_gh_issue: bool = True,
    evidence_json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Write 4 per-investigator council briefs and a valid Fractalpus bus launch manifest JSON."""
    manifest_path = Path(manifest_out).resolve()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_briefs_dir = (
        Path(briefs_dir).resolve()
        if briefs_dir is not None
        else (manifest_path.parent / "briefs").resolve()
    )
    resolved_briefs_dir.mkdir(parents=True, exist_ok=True)
    ev_path = Path(evidence_json_path).resolve() if evidence_json_path else None

    packets_by_slot: dict[str, Mapping[str, Any]] = {
        str(p.get("investigator", "")): p for p in evidence.council_review_packets
    }
    conversations: list[dict[str, Any]] = []
    brief_files: dict[str, str] = {}

    for slot, role, title in _COUNCIL_INVESTIGATOR_SPECS:
        brief_path = resolved_briefs_dir / f"{slot}.md"
        out_dir = (resolved_briefs_dir.parent / "outputs" / slot).resolve()
        brief_md = _format_council_brief(
            slot,
            title,
            packets_by_slot.get(slot, {}),
            repo_root=repo_root,
            output_dir=out_dir,
            evidence_json_path=ev_path,
        )
        brief_path.write_text(brief_md, encoding="utf-8")
        brief_files[slot] = str(brief_path)

        conv_entry: dict[str, Any] = {
            "slot": slot,
            "title": title,
            "role": role,
            "level": council_level,
            "auto_role_layer": True,
            "brief_file": str(brief_path),
            "output_dir": str(out_dir),
            "tags": ["exorcise", "council", slot],
        }
        if no_gh_issue:
            conv_entry["no_gh_issue"] = True
        if parent_cid:
            conv_entry["parent_conversation_id"] = str(parent_cid)
        conversations.append(conv_entry)

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_root.resolve()),
        "conversations": conversations,
        "no_gh_issue": bool(no_gh_issue),
        "auto_role_layer": True,
        "tags": ["exorcise", "council", "read-only"],
        "metadata": {
            "generator": "fractalpus.exorcist",
            "repo_name": evidence.repo_name,
            "harvested_utc": evidence.harvested_utc,
            "briefs_dir": str(resolved_briefs_dir),
            "evidence_json_path": str(ev_path) if ev_path is not None else None,
        },
    }
    if parent_cid:
        manifest["parent_conversation_id"] = str(parent_cid)

    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return {
        "manifest_path": str(manifest_path),
        "briefs_dir": str(resolved_briefs_dir),
        "brief_files": brief_files,
        "council_level": council_level,
        "no_gh_issue": bool(no_gh_issue),
        "parent_conversation_id": str(parent_cid) if parent_cid else None,
        "conversation_count": len(conversations),
    }


def _build_exorcism_receipt(
    assessment: ExorcismAssessment,
    *,
    jev_model: str = DEFAULT_JEV_MODEL,
    compost_result: CompostResult | None = None,
    council_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a sanitized, secret-free JSON receipt for ``.ops/exorcism_receipt.json``."""
    pricing_basis = "TypeSafe Std 2027"
    est_cost_fn: Callable[[int, int], float] | None = None
    try:
        from fractalpus.budget.ledger import (
            HOSTED_JEV_PRICING_BASIS,
            estimate_hosted_jev_cost_usd,
        )

        pricing_basis = str(HOSTED_JEV_PRICING_BASIS)
        est_cost_fn = estimate_hosted_jev_cost_usd
    except ImportError:
        est_cost_fn = None

    jev_call_ids: list[str] = []
    total_input_tokens = 0
    total_output_tokens = 0
    est_cost_usd = 0.0
    answered_models: list[str] = []

    for rec in assessment.jev_receipts:
        cid = rec.get("call_id")
        if cid:
            jev_call_ids.append(str(cid))
        am = rec.get("answered_model")
        if am and str(am) not in answered_models:
            answered_models.append(str(am))
        in_tok = rec.get("input_tokens")
        out_tok = rec.get("output_tokens")
        if isinstance(in_tok, int) and in_tok > 0:
            total_input_tokens += in_tok
        if isinstance(out_tok, int) and out_tok > 0:
            total_output_tokens += out_tok
        if est_cost_fn is not None and (
            (isinstance(in_tok, int) and in_tok > 0)
            or (isinstance(out_tok, int) and out_tok > 0)
        ):
            est_cost_usd += float(
                est_cost_fn(
                    in_tok if isinstance(in_tok, int) and in_tok > 0 else 0,
                    out_tok if isinstance(out_tok, int) and out_tok > 0 else 0,
                )
            )

    summary = assessment.summary
    jev_ok = int(summary.get("jev_ok_count", 0) or 0)
    jev_failed = int(summary.get("jev_failed_count", 0) or 0)
    is_jev_mode = assessment.evaluation_mode == EVALUATION_MODE_JEV_LIVE
    fallback_mode: str | None = None
    if is_jev_mode and jev_ok == 0:
        fallback_mode = "fallback_deterministic"

    archive_sha256s: dict[str, str] = {}
    if compost_result is not None:
        for entry in compost_result.archived_files:
            orig = str(entry.get("original_path", "")).replace("\\", "/")
            sha = str(entry.get("sha256", ""))
            if orig and sha:
                archive_sha256s[orig] = sha

    model_id: str | None
    if is_jev_mode:
        model_id = answered_models[0] if answered_models else jev_model
    else:
        model_id = None

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "repo_name": assessment.repo_name,
        "evaluation_mode": assessment.evaluation_mode,
        "model_id": model_id,
        "pricing_basis": pricing_basis,
        "est_cost_usd": round(est_cost_usd, 8),
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "jev_call_ids": jev_call_ids,
        "jev_receipts_count": len(assessment.jev_receipts),
        "jev_ok_count": jev_ok,
        "jev_failed_count": jev_failed,
        "fallback_mode": fallback_mode,
        "ops_path_hits": _count_ops_path_hits(assessment),
        "archive_sha256s": archive_sha256s,
        "bucket_counts": {
            "bucket_a": int(summary.get("bucket_a_count", 0) or 0),
            "bucket_b": int(summary.get("bucket_b_count", 0) or 0),
            "bucket_c_lanes": int(summary.get("bucket_c_lanes", 0) or 0),
        },
        "dry_run": compost_result is None or compost_result.dry_run,
        **(
            {"council_manifest": dict(council_manifest)}
            if council_manifest is not None
            else {}
        ),
    }


def _persist_exorcism_receipt(repo_root: Path, receipt: dict[str, Any]) -> Path:
    receipt_path = repo_root / DEFAULT_RECEIPT_REL_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(
        receipt_path,
        (json.dumps(receipt, indent=2, sort_keys=False) + "\n").encode("utf-8"),
    )
    return receipt_path


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -B -m fractalpus.exorcist``."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.live_jev and args.council_verdicts:
        sys.stderr.write(
            "error: --live-jev and --council-verdicts are mutually exclusive\n"
        )
        return 2
    if args.harvest and (args.live_jev or args.council_verdicts):
        sys.stderr.write(
            "error: --harvest cannot be combined with --live-jev or --council-verdicts\n"
        )
        return 2

    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        sys.stderr.write(f"error: repository directory not found: {repo_root}\n")
        return 2

    has_intelligence = bool(args.live_jev or args.council_verdicts)
    if args.apply_compost and not has_intelligence:
        sys.stderr.write(
            "error: --apply-compost requires --live-jev or --council-verdicts\n"
        )
        return 2

    confirmed_judgment_ids: list[str] | None = None
    if args.apply_compost:
        if (
            not args.yes_all_bucket_b
            and not args.confirmed_id
            and not args.confirmed_ids_file
        ):
            sys.stderr.write(
                "error: --apply-compost requires --confirmed-id, "
                "--confirmed-ids-file, or --yes-all-bucket-b\n"
            )
            return 2
        if not args.yes_all_bucket_b:
            ids: list[str] = []
            if args.confirmed_id:
                ids.extend(str(x).strip() for x in args.confirmed_id if str(x).strip())
            if args.confirmed_ids_file:
                try:
                    ids.extend(_load_confirmed_ids_file(args.confirmed_ids_file))
                except (ValueError, OSError, json.JSONDecodeError) as exc:
                    sys.stderr.write(f"error: {exc}\n")
                    return 2
            confirmed_judgment_ids = list(dict.fromkeys(ids))

    verdicts: list[SemanticJudgment] | None = None
    if args.council_verdicts:
        try:
            verdicts = load_council_verdicts(args.council_verdicts)
        except ValueError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2

    try:
        evidence = harvest_repo_evidence(
            repo_root,
            max_doc_chars=args.max_doc_chars,
            max_files=args.max_files,
        )
        assessment = evaluate_evidence_with_intelligence(
            evidence,
            live_jev=bool(args.live_jev),
            council_verdicts=verdicts,
            jev_model=args.jev_model,
            receipts_path=args.receipts_path,
            include_non_rule_docs=bool(args.include_non_rule_docs),
        )
        compost_result: CompostResult | None = None
        if args.apply_compost:
            compost_result = apply_lossless_compost(
                repo_root,
                assessment,
                dry_run=False,
                archive_root=args.archive_dir,
                confirmed_judgment_ids=confirmed_judgment_ids,
                include_non_rule_docs=bool(args.include_non_rule_docs),
            )
        modularize_plan: dict[str, Any] | None = None
        if args.modularize:
            modularize_plan = _run_modularize_plan(
                repo_root,
                targets=args.modularize_target,
                dry_run=True,
                top_n=args.modularize_top_n,
            )
        council_manifest_meta: dict[str, Any] | None = None
        if args.council_manifest_out:
            council_manifest_meta = emit_council_manifest(
                repo_root,
                evidence,
                args.council_manifest_out,
                briefs_dir=args.council_briefs_dir,
                parent_cid=args.parent_cid,
                council_level=args.council_level,
                no_gh_issue=bool(args.council_no_gh_issue),
                evidence_json_path=args.json_out,
            )
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    report_md = render_exorcism_report_markdown(
        assessment,
        compost_result=compost_result,
        modularize_plan=modularize_plan,
    )
    receipt = _build_exorcism_receipt(
        assessment,
        jev_model=args.jev_model,
        compost_result=compost_result,
        council_manifest=council_manifest_meta,
    )
    _persist_exorcism_receipt(repo_root, receipt)

    payload = assessment.to_dict()
    payload["exorcism_receipt"] = receipt
    if compost_result is not None:
        payload["compost_result"] = compost_result.to_dict()
    if modularize_plan is not None:
        payload["modularize_plan"] = modularize_plan
    if council_manifest_meta is not None:
        payload["council_manifest"] = council_manifest_meta

    if args.report_out:
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report_md + "\n", encoding="utf-8")

    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(payload, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )

    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=False) + "\n")
    else:
        sys.stdout.write(report_md + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
