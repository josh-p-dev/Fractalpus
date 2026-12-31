"""Shared constants, data models, protocols, and basic helpers for exorcist."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Protocol
import uuid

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
        ".worktrees",
        "worktrees",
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

# NOTE: pytest's bare `monkeypatch` identifier is excluded so environment
# isolation (`monkeypatch.setenv`/`delenv`/`chdir`) does not inflate mock ratios.
# Dependency-replacement attributes (`monkeypatch.setattr`/`setitem`) are tracked
# separately via `_MONKEYPATCH_MOCK_ATTRS` in `harvester_config._is_mock_reference_node`.
_MONKEYPATCH_MOCK_ATTRS: frozenset[str] = frozenset({"setattr", "setitem"})

_MOCK_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "mock",
        "Mock",
        "MagicMock",
        "AsyncMock",
        "NonCallableMock",
        "patch",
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


def _facade_attr(name: str, default: Any) -> Any:
    facade = sys.modules.get("fractalpus.exorcist")
    if facade is None:
        try:
            facade = importlib.import_module("fractalpus.exorcist")
        except Exception:
            facade = None
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


_ACTIVE_EXORCIST_OPS_DIR: contextvars.ContextVar[Path | None] = (
    contextvars.ContextVar("exorcist_ops_dir", default=None)
)


class _ExorcistDecisionEffectBuffer:
    """Thread-safe batch buffer for exorcist ledger emissions inside a context."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []

    def append(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._entries.append(entry)

    def drain(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._entries:
                return []
            drained = self._entries
            self._entries = []
            return drained


_ACTIVE_EXORCIST_BUFFER: contextvars.ContextVar[
    _ExorcistDecisionEffectBuffer | None
] = contextvars.ContextVar("exorcist_decision_effect_buffer", default=None)


def _flush_exorcist_buffer(buf: _ExorcistDecisionEffectBuffer) -> int:
    """Flush all buffered DecisionContractV1/DecisionEffectV1 entries in one batch per ledger."""
    entries = buf.drain()
    if not entries:
        return 0
    try:
        from fractalpus.octopus_ledger import emitter as _em
    except Exception:
        return 0

    grouped: dict[Path, list[dict[str, Any]]] = {}
    fallback_entries: list[dict[str, Any]] = []

    for entry in entries:
        try:
            ledger_path = _em.resolve_ledger_path(ops_dir=entry["ops_dir"])
            exec_id = uuid.uuid4().hex
            record = _em._build_record(
                organ_id=entry["organ_id"],
                event_type=entry["event_type"],
                phase=entry["phase"],
                latency_ms=0.0,
                tokens_saved_est=0,
                cost_usd_saved=0.0,
                detail=entry["detail"],
                execution_id=exec_id,
                kind="organ",
                ts_utc=_em._utc_now_iso(),
                provenance=entry["provenance"],
                execution_mode=None,
                decision_contract=entry["decision_contract"],
                decision_effect=entry["decision_effect"],
            )
            records = [record]
            if entry["paired"] and record.get("event_type") == "effective":
                inv_detail = dict(record.get("detail") or {})
                inv_detail["decision_effect_state"] = "INVOKED"
                inv_detail["operational_credit"] = 0.0
                inv_detail.pop("downgraded_from", None)
                inv_detail.pop("unverified_effective", None)
                if not (
                    isinstance(entry["detail"], dict)
                    and entry["detail"].get("outcome_label")
                ):
                    inv_detail.pop("outcome_label", None)
                if not (
                    isinstance(entry["detail"], dict)
                    and entry["detail"].get("evidence")
                ):
                    inv_detail.pop("evidence", None)
                invoked_record = dict(
                    record,
                    event_id=uuid.uuid4().hex,
                    event_type="invoked",
                    effectiveness_state="executed",
                    stage="invoked",
                    state="invoked",
                    execution_mode=record["execution_mode"],
                    latency_ms=0.0,
                    tokens_saved_est=0,
                    cost_usd_saved=0.0,
                    detail=inv_detail,
                )
                records.insert(0, invoked_record)
            grouped.setdefault(ledger_path, []).extend(records)
        except Exception:
            fallback_entries.append(entry)

    flushed = 0
    for ledger_path, records in grouped.items():
        try:
            if _em._atomic_append_records(ledger_path, records):
                flushed += len(records)
        except Exception:
            continue

    for entry in fallback_entries:
        try:
            res = _em.record_organ_activation(
                entry["organ_id"],
                phase=entry["phase"],
                invoked=True,
                effective=entry["effective"],
                provenance=entry["provenance"],
                decision_contract=entry["decision_contract"],
                decision_effect=entry["decision_effect"],
                detail=entry["detail"],
                ops_dir=entry["ops_dir"],
            )
            if res is not None:
                flushed += 1
        except Exception:
            continue
    return flushed


@contextmanager
def exorcist_ops_dir_context(ops_dir: str | Path | None) -> Iterator[None]:
    """Scope the default ledger ops_dir and batch emissions for nested exorcist cells."""
    target = Path(ops_dir) if ops_dir is not None else None
    buf = _ExorcistDecisionEffectBuffer()
    ops_token = _ACTIVE_EXORCIST_OPS_DIR.set(target)
    buf_token = _ACTIVE_EXORCIST_BUFFER.set(buf)
    try:
        yield
    finally:
        try:
            _flush_exorcist_buffer(buf)
        finally:
            _ACTIVE_EXORCIST_BUFFER.reset(buf_token)
            _ACTIVE_EXORCIST_OPS_DIR.reset(ops_token)


def emit_exorcist_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open DecisionContractV1/DecisionEffectV1 ledger emitter for exorcist cells."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = (
        None
        if os.environ.get("FRACTALPUS_OPS_DIR")
        else (ops_dir if ops_dir is not None else _ACTIVE_EXORCIST_OPS_DIR.get())
    )
    eff_bool = bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff_bool else "INVOKED",
        "provenance": provenance,
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": eff_bool,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    merged_detail = {"action": action, **(detail or {})}
    phase = f"exorcist_cells:{action}"
    event_type = "effective" if eff_bool else "invoked"
    active_buf = _ACTIVE_EXORCIST_BUFFER.get()
    if active_buf is not None:
        active_buf.append(
            {
                "organ_id": organ_id,
                "phase": phase,
                "event_type": event_type,
                "paired": eff_bool,
                "effective": eff_bool,
                "provenance": provenance,
                "decision_contract": contract,
                "decision_effect": effect,
                "detail": merged_detail,
                "ops_dir": eff_ops,
            }
        )
        return {
            "organ_id": organ_id,
            "phase": phase,
            "event_type": event_type,
            "provenance": provenance,
            "decision_contract": contract,
            "decision_effect": effect,
            "detail": merged_detail,
            "buffered": True,
        }
    try:
        return record_organ_activation(
            organ_id,
            phase=phase,
            invoked=True,
            effective=eff_bool,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail=merged_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None
