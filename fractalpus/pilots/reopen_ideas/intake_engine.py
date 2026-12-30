"""Downstream deferred-idea, ADR & assumption-expiry intake engine.

Mines deferred ADRs (``docs/adr/``, ``docs/decisions/``), ``TODO(blocked-by:...)``
annotations, and graveyard notes in any downstream repository into
``.ops/reopen_radar.jsonl`` using the existing :mod:`fractalpus.reopen_radar`
schema and atomic registry.

Extraction pipeline:
- **S0 (deterministic, offline-first):** pure-stdlib regex/markdown parser
  extracting explicit numeric comparisons and capability unlock predicates.
- **S2 (optional ``:floor`` DeepSeek refinement):** when a live OpenRouter key
  is available (or an injected client is supplied), refines extracted predicates
  into stricter falsifiable :class:`TriggerCondition` entries. Any missing key,
  network error, or malformed JSON falls back gracefully to S0.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tokenize
from typing import Any

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.pilots.unhollow.unhollow_engine import scan_unhollow
from fractalpus.reopen_radar import (
    DEFAULT_STORE_REL,
    VALID_OPERATORS,
    RadarHypothesis,
    ReopenRadarRegistry,
    TriggerCondition,
    utc_now_iso,
)

DEFAULT_S2_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

_MAX_FILE_BYTES = 1_048_576  # 1 MiB safety bound for text scanning

_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".ops",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        "target",
        ".next",
        ".turbo",
        "tests",
        "test",
        "__tests__",
        "fixtures",
        "testdata",
    }
)

_TEST_FILE_RE = re.compile(
    r"^(?:test_.*|.*_test)\.[a-z0-9]+$|\.(?:test|spec)\.[a-z0-9]+$",
    re.IGNORECASE,
)

_PLACEHOLDER_BLOCKERS: frozenset[str] = frozenset(
    {
        "todo",
        "tbd",
        "fixme",
        "foo",
        "bar",
        "baz",
        "example",
        "placeholder",
        "xxx",
        "none",
        "n/a",
        "na",
        "blocker",
        "reason",
        "id",
        "issue",
    }
)

_INACTIVE_GRAVEYARD_STATUSES: frozenset[str] = frozenset(
    {"resolved", "closed", "superseded", "inactive", "archived_resolved", "fixed"}
)

_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".sh",
        ".ps1",
        ".sql",
        ".yaml",
        ".yml",
        ".toml",
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".blood",
    }
)

_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".txt", ".rst"})

_DEFERRED_STATUS_RE = re.compile(
    r"\b(deferred|postponed|on[\s_-]?hold|parked|parking[\s_-]?lot|rejected|superseded|infeasible|blocked)\b",
    re.IGNORECASE,
)

_STATUS_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*{1,2})?status(?:\*{1,2})?\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)

_EXPIRY_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*{1,2})?(?:expiry|expires|review[\s_-]?by|revisit[\s_-]?by)(?:\*{1,2})?\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")

_TODO_BLOCKED_RE = re.compile(
    r"TODO\(\s*blocked[-_\s]?by\s*:\s*([^)]+?)\s*\)\s*:?\s*(.*?)\s*$",
    re.IGNORECASE,
)

# Explicit numeric comparison: e.g. "hook_latency_ms <= 10", "cost < $0.50", "latency <= 20 ms"
_NUMERIC_PREDICATE_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"([a-zA-Z][a-zA-Z0-9_.-]{1,48})"
    r"\s*(<=|>=|==|!=|<|>)\s*"
    r"\$?(-?\d+(?:\.\d+)?)"
    r"\s*(ms|sec|secs|seconds?|s|mb|gb|kb|usd|%|tok|tokens|rps|hz|k|m)?\b",
    re.IGNORECASE,
)

_CAPABILITY_KEYWORD_RE = re.compile(
    r"(?:when|once|after|unlock(?:ed)?[\s_-]+when|requires?|capability)\s+"
    r"(?:`([a-zA-Z][a-zA-Z0-9_.-]{2,48})`|([a-z][a-z0-9_]{2,40}))",
    re.IGNORECASE,
)

_ISSUE_REF_RE = re.compile(r"^(?:GH-|#)?\d+$", re.IGNORECASE)

_UNIT_MAP: dict[str, str] = {
    "ms": "ms",
    "s": "s",
    "sec": "s",
    "secs": "s",
    "second": "s",
    "seconds": "s",
    "mb": "MB",
    "gb": "GB",
    "kb": "KB",
    "usd": "USD",
    "%": "%",
    "tok": "tokens",
    "tokens": "tokens",
    "rps": "rps",
    "hz": "Hz",
    "k": "k",
    "m": "M",
}

_ADR_DIRS: tuple[str, ...] = ("docs/adr", "docs/decisions")
_GRAVEYARD_DIRS: tuple[str, ...] = ("docs/graveyard", ".ops/graveyard")
_GRAVEYARD_JSONL_PATHS: tuple[str, ...] = (".ops/graveyard.jsonl",)


def _slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    if not slug:
        slug = "idea"
    return slug[:max_len].strip("_") or "idea"


def _normalize_metric_key(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", raw.strip().lower()).strip("_")
    return cleaned or "metric"


def _rel_posix(path: Path, repo_root: Path) -> str:
    try:
        return str(path.resolve().relative_to(repo_root.resolve())).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def _read_text_safe(path: Path) -> str | None:
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            return None
        return raw.decode("utf-8-sig", errors="replace")
    except OSError:
        return None


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse minimal ``key: value`` YAML frontmatter without external deps."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, min(len(lines), 80)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip().strip("\"'")
        if key:
            meta[key] = val
    return meta, "\n".join(lines[end_idx + 1 :])


def _split_markdown_sections(body: str) -> list[tuple[int, str, str]]:
    """Split markdown text into ``(level, heading, content)`` tuples."""
    sections: list[tuple[int, str, str]] = []
    cur_level = 0
    cur_heading = ""
    cur_lines: list[str] = []
    for line in body.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            if cur_heading or cur_lines:
                sections.append((cur_level, cur_heading, "\n".join(cur_lines).strip()))
            cur_level = len(m.group(1))
            cur_heading = m.group(2).strip()
            cur_lines = []
        else:
            cur_lines.append(line)
    if cur_heading or cur_lines:
        sections.append((cur_level, cur_heading, "\n".join(cur_lines).strip()))
    return sections


def _coerce_number(raw: str) -> int | float:
    val = float(raw)
    return int(val) if val.is_integer() and "." not in raw else val


def extract_predicates_s0(
    text: str,
    *,
    blocker: str = "",
    fallback_slug: str = "unlock_condition",
) -> tuple[TriggerCondition, ...]:
    """Deterministically extract falsifiable numeric/capability unlock predicates.

    Always returns at least one valid :class:`TriggerCondition`.
    """
    conditions: list[TriggerCondition] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(cond: TriggerCondition) -> None:
        sig = (cond.metric_key, cond.operator, repr(cond.threshold))
        if sig in seen:
            return
        seen.add(sig)
        conditions.append(cond)

    combined = f"{blocker}\n{text}" if blocker else text

    # 1. Explicit numeric comparisons (highest signal).
    for match in _NUMERIC_PREDICATE_RE.finditer(combined):
        raw_key, op, raw_num, raw_unit = match.groups()
        key = _normalize_metric_key(raw_key)
        if key in {"http", "https", "adr", "todo", "rfc", "issue", "pr", "v", "metric"}:
            continue
        if op not in VALID_OPERATORS:
            continue
        unit = _UNIT_MAP.get((raw_unit or "").lower(), raw_unit or "")
        threshold = _coerce_number(raw_num)
        _add(
            TriggerCondition(
                metric_key=key,
                operator=op,
                threshold=threshold,
                unit=unit,
                description=f"S0 numeric predicate: {match.group(0).strip()}",
            )
        )

    # 2. Explicit blocker reference from TODO(blocked-by:...).
    if blocker.strip():
        clean_blocker = blocker.strip()
        if _ISSUE_REF_RE.match(clean_blocker):
            _add(
                TriggerCondition(
                    metric_key="resolved_blockers",
                    operator="contains",
                    threshold=clean_blocker,
                    description=f"Unlocked when blocker {clean_blocker} is resolved",
                )
            )
        elif not _NUMERIC_PREDICATE_RE.search(clean_blocker):
            flag_key = _normalize_metric_key(clean_blocker)
            _add(
                TriggerCondition(
                    metric_key=flag_key,
                    operator="==",
                    threshold=True,
                    description=f"Unlocked when capability/blocker '{clean_blocker}' is live",
                )
            )

    # 3. Capability keywords in ADR/graveyard prose if no numeric/blocker predicate found.
    if not conditions:
        for match in _CAPABILITY_KEYWORD_RE.finditer(text):
            raw_cap = match.group(1) or match.group(2)
            if not raw_cap:
                continue
            cap_key = _normalize_metric_key(raw_cap)
            if cap_key in {"the", "this", "that", "new", "our", "all", "any", "not"}:
                continue
            _add(
                TriggerCondition(
                    metric_key=cap_key,
                    operator="==",
                    threshold=True,
                    description=f"S0 capability predicate extracted from '{match.group(0).strip()}'",
                )
            )
            if len(conditions) >= 2:
                break

    # 4. Guaranteed fallback falsifiable predicate so every idea is evaluable.
    if not conditions:
        _add(
            TriggerCondition(
                metric_key=f"{_slugify(fallback_slug, max_len=32)}_ready",
                operator="==",
                threshold=True,
                description=f"Unlock predicate for {fallback_slug} (refine with live metrics)",
            )
        )

    return tuple(conditions)


def _normalize_text_token(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def _normalized_idea_key(title: str, source_kind: str, blocker: str) -> str:
    """Normalized lowercase collapsed-whitespace key scoped to a source kind."""
    return "|".join(
        [
            _normalize_text_token(source_kind),
            _normalize_text_token(title),
            _normalize_text_token(blocker),
        ]
    )


def _cross_source_dedup_key(title: str, blocker: str) -> str:
    """Normalized cross-source key on ``(title, blocker)``."""
    return "|".join(
        [
            _normalize_text_token(title),
            _normalize_text_token(blocker),
        ]
    )


def compute_intake_fingerprint(
    source_kind: str,
    source_path: str,
    title: str,
    blocker: str = "",
) -> str:
    """Compute a deterministic content fingerprint for idempotent deduplication."""
    raw = "|".join(
        [
            source_kind.strip().lower(),
            source_path.replace("\\", "/").strip().lower(),
            re.sub(r"\s+", " ", title.strip().lower()),
            re.sub(r"\s+", " ", blocker.strip().lower()),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ReopenIdeaV1:
    """Structured deferred idea mined from a downstream repository."""

    hypothesis_id: str
    title: str
    source_kind: str  # "adr" | "todo_blocked" | "graveyard"
    source_path: str
    line_number: int = 1
    description: str = ""
    reason_deferred: str = ""
    blocker: str = ""
    conditions: tuple[TriggerCondition, ...] = ()
    tags: tuple[str, ...] = ()
    proposed_wave_action: str = ""
    expiry_utc: str | None = None
    extraction_mode: str = "s0_deterministic"
    intake_fingerprint: str = ""
    falsification_criteria: tuple[str, ...] = ()
    schema_version: str = "ReopenIdeaV1"

    def __post_init__(self) -> None:
        if not self.intake_fingerprint:
            fp = compute_intake_fingerprint(
                self.source_kind,
                self.source_path,
                self.title,
                self.blocker,
            )
            object.__setattr__(self, "intake_fingerprint", fp)
        if not self.falsification_criteria:
            if self.conditions:
                criteria = tuple(
                    f"{c.metric_key} {c.operator} {c.threshold}"
                    + (f" {c.unit}" if c.unit else "")
                    + (f" ({c.description})" if c.description else "")
                    for c in self.conditions
                )
            else:
                target = self.blocker.strip() or self.title.strip() or self.hypothesis_id
                criteria = (f"Falsify deferred assumption for '{target}' with live evidence",)
            object.__setattr__(self, "falsification_criteria", criteria)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hypothesis_id": self.hypothesis_id,
            "title": self.title,
            "source_kind": self.source_kind,
            "source_path": self.source_path,
            "line_number": self.line_number,
            "description": self.description,
            "reason_deferred": self.reason_deferred,
            "blocker": self.blocker,
            "conditions": [c.to_dict() for c in self.conditions],
            "falsification_criteria": list(self.falsification_criteria),
            "tags": list(self.tags),
            "proposed_wave_action": self.proposed_wave_action,
            "expiry_utc": self.expiry_utc,
            "extraction_mode": self.extraction_mode,
            "intake_fingerprint": self.intake_fingerprint,
        }

    def to_hypothesis(self, *, now_utc: str | None = None) -> RadarHypothesis:
        """Convert into the canonical ``fractalpus.reopen_radar.RadarHypothesis``."""
        now = now_utc or utc_now_iso()
        return RadarHypothesis(
            hypothesis_id=self.hypothesis_id,
            title=self.title,
            description=self.description,
            status="dormant",
            conditions=self.conditions,
            match_mode="any" if len(self.conditions) > 1 else "all",
            tags=self.tags,
            affected_globs=(self.source_path,),
            reason_deferred=self.reason_deferred,
            proposed_wave_action=self.proposed_wave_action
            or f"Re-evaluate deferred {self.source_kind} from {self.source_path}",
            created_at_utc=now,
            updated_at_utc=now,
            expiry_utc=self.expiry_utc,
            metadata={
                "schema_version": self.schema_version,
                "source_kind": self.source_kind,
                "source_path": self.source_path,
                "line_number": self.line_number,
                "blocker": self.blocker,
                "extraction_mode": self.extraction_mode,
                "intake_fingerprint": self.intake_fingerprint,
                "falsification_criteria": list(self.falsification_criteria),
            },
        )


@dataclass(frozen=True)
class IntakeReport:
    """Summary receipt produced by :func:`scan_and_ingest`."""

    repo_root: str
    store_path: str
    evaluated_at_utc: str
    scanned_files: int
    mined_count: int
    ingested_count: int
    skipped_existing_count: int
    s2_enabled: bool
    s2_refined_count: int
    s2_fallback_count: int
    source_counts: dict[str, int]
    hypothesis_ids: tuple[str, ...]
    ideas: tuple[ReopenIdeaV1, ...] = field(default_factory=tuple)
    dry_run: bool = False
    duplicate_filtered_count: int = 0
    deduplicated_fingerprints: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": "ReopenIdeasIntakeReportV1",
            "repo_root": self.repo_root,
            "store_path": self.store_path,
            "evaluated_at_utc": self.evaluated_at_utc,
            "scanned_files": self.scanned_files,
            "mined_count": self.mined_count,
            "ingested_count": self.ingested_count,
            "skipped_existing_count": self.skipped_existing_count,
            "duplicate_filtered_count": self.duplicate_filtered_count,
            "deduplicated_fingerprints": list(self.deduplicated_fingerprints),
            "s2_enabled": self.s2_enabled,
            "s2_refined_count": self.s2_refined_count,
            "s2_fallback_count": self.s2_fallback_count,
            "source_counts": dict(self.source_counts),
            "hypothesis_ids": list(self.hypothesis_ids),
            "ideas": [idea.to_dict() for idea in self.ideas],
            "dry_run": self.dry_run,
        }


def _extract_adr_idea(path: Path, repo_root: Path) -> ReopenIdeaV1 | None:
    text = _read_text_safe(path)
    if not text:
        return None
    frontmatter, body = _parse_frontmatter(text)
    sections = _split_markdown_sections(body)

    status_text = frontmatter.get("status", "")
    expiry_text = (
        frontmatter.get("expiry")
        or frontmatter.get("expires")
        or frontmatter.get("review_by")
        or frontmatter.get("review-by")
        or frontmatter.get("revisit_by")
        or frontmatter.get("revisit-by")
        or ""
    )
    title = frontmatter.get("title", "")
    reason_deferred = ""
    predicate_chunks: list[str] = []

    for level, heading, content in sections:
        h_low = heading.lower()
        if level == 1 and not title and heading:
            title = heading
        if "status" in h_low and not status_text:
            status_text = content.splitlines()[0].strip() if content else ""
        if any(k in h_low for k in ("context", "rationale", "reason", "decision")) and content:
            if not reason_deferred:
                reason_deferred = content.splitlines()[0].strip()
        if any(k in h_low for k in ("reopen", "unlock", "revisit", "trigger", "criteria")) and content:
            predicate_chunks.append(content)

    # Scan body lines for inline Status:/Expiry: markers when not in frontmatter.
    if not status_text or not expiry_text:
        for line in body.splitlines()[:60]:
            if not status_text:
                m_status = _STATUS_LINE_RE.match(line)
                if m_status:
                    status_text = m_status.group(1).strip()
            if not expiry_text:
                m_exp = _EXPIRY_LINE_RE.match(line)
                if m_exp:
                    expiry_text = m_exp.group(1).strip()

    if not status_text or not _DEFERRED_STATUS_RE.search(status_text):
        return None

    rel_path = _rel_posix(path, repo_root)
    if not title:
        title = path.stem.replace("-", " ").replace("_", " ").strip()
    if not reason_deferred:
        reason_deferred = status_text

    predicate_source = "\n".join(predicate_chunks) if predicate_chunks else body
    conditions = extract_predicates_s0(
        predicate_source,
        fallback_slug=_slugify(path.stem),
    )

    short_hash = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:8]
    hypothesis_id = f"adr-{_slugify(path.stem, max_len=28)}-{short_hash}"

    return ReopenIdeaV1(
        hypothesis_id=hypothesis_id,
        title=title,
        source_kind="adr",
        source_path=rel_path,
        line_number=1,
        description=f"Deferred ADR ({status_text}): {title}",
        reason_deferred=reason_deferred,
        conditions=conditions,
        tags=("adr", "deferred", "intake"),
        proposed_wave_action=f"Revisit {rel_path} once reopen trigger conditions match.",
        expiry_utc=expiry_text or None,
        extraction_mode="s0_deterministic",
    )


def mine_adr_files(repo_root: Path) -> tuple[list[ReopenIdeaV1], int]:
    """Mine deferred ADRs from ``docs/adr/`` and ``docs/decisions/``."""
    root = Path(repo_root).resolve()
    ideas: list[ReopenIdeaV1] = []
    scanned = 0
    for rel_dir in _ADR_DIRS:
        adr_dir = root / rel_dir
        if not adr_dir.is_dir():
            continue
        for path in sorted(adr_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in _DOC_EXTENSIONS:
                continue
            scanned += 1
            idea = _extract_adr_idea(path, root)
            if idea is not None:
                ideas.append(idea)
    return ideas, scanned


def _is_placeholder_blocker(blocker: str) -> bool:
    """Return True for placeholder, template, regex, or punctuation-only blockers."""
    cleaned = blocker.strip()
    if not cleaned:
        return True
    # Reject ellipsis or punctuation-only strings.
    if not any(ch.isalnum() for ch in cleaned):
        return True
    # Reject angle-bracket template placeholders like <blocker> or <...>.
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return True
    # Reject regex pattern fragments (e.g. from source code defining the matcher).
    if any(tok in cleaned for tok in ("[^", "\\s", "\\w", "(?", "+?")):
        return True
    # Reject known placeholder tokens.
    low = cleaned.lower().strip("`\"'.,:;!?()[]{}")
    if not low or low in _PLACEHOLDER_BLOCKERS:
        return True
    return False


def _extract_python_comment_lines(text: str) -> list[tuple[int, str]]:
    """Return ``(lineno, comment_text)`` pairs from Python source, ignoring docstrings/literals."""
    comments: list[tuple[int, str]] = []
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for tok in tokens:
            if tok.type == tokenize.COMMENT:
                comments.append((tok.start[0], tok.string))
    except (tokenize.TokenError, IndentationError):
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                comments.append((lineno, stripped))
    return comments


def _iter_repo_files(repo_root: Path) -> Iterable[Path]:
    root = Path(repo_root).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        rel_dir = _rel_posix(base, root).lower()
        if rel_dir == "fractalpus/pilots/reopen_ideas" or rel_dir.startswith(
            "fractalpus/pilots/reopen_ideas/"
        ):
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
        for fname in sorted(filenames):
            if _TEST_FILE_RE.search(fname):
                continue
            p = base / fname
            if p.suffix.lower() in _TEXT_EXTENSIONS:
                yield p


def mine_todo_blocked(repo_root: Path) -> tuple[list[ReopenIdeaV1], int]:
    """Mine ``TODO(blocked-by:...)`` annotations across repository text files."""
    root = Path(repo_root).resolve()
    ideas: list[ReopenIdeaV1] = []
    scanned = 0
    for path in _iter_repo_files(root):
        rel_path = _rel_posix(path, root)
        scanned += 1
        text = _read_text_safe(path)
        if not text or "blocked" not in text.lower():
            continue
        suffix = path.suffix.lower()
        if suffix in {".py", ".pyi"}:
            candidate_lines: Iterable[tuple[int, str]] = _extract_python_comment_lines(text)
        else:
            candidate_lines = enumerate(text.splitlines(), start=1)
        for lineno, line in candidate_lines:
            m = _TODO_BLOCKED_RE.search(line)
            if not m:
                continue
            blocker = m.group(1).strip()
            if _is_placeholder_blocker(blocker):
                continue
            note = m.group(2).strip().rstrip("*/").strip()
            title = note if note else f"TODO blocked by {blocker}"
            conditions = extract_predicates_s0(
                note,
                blocker=blocker,
                fallback_slug=_slugify(blocker),
            )
            norm_note = re.sub(r"\s+", " ", note.lower())
            digest_src = f"{rel_path}|{blocker.lower()}|{norm_note}"
            short_hash = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:10]
            hypothesis_id = f"todo-{short_hash}"
            ideas.append(
                ReopenIdeaV1(
                    hypothesis_id=hypothesis_id,
                    title=title,
                    source_kind="todo_blocked",
                    source_path=rel_path,
                    line_number=lineno,
                    description=line.strip(),
                    reason_deferred=f"Blocked by: {blocker}",
                    blocker=blocker,
                    conditions=conditions,
                    tags=("todo_blocked", "deferred", "intake"),
                    proposed_wave_action=f"Unblock and implement TODO in {rel_path}:{lineno}.",
                    extraction_mode="s0_deterministic",
                )
            )
    return ideas, scanned


def _extract_graveyard_ideas(path: Path, repo_root: Path) -> list[ReopenIdeaV1]:
    text = _read_text_safe(path)
    if not text:
        return []
    _, body = _parse_frontmatter(text)
    sections = _split_markdown_sections(body)
    rel_path = _rel_posix(path, repo_root)
    ideas: list[ReopenIdeaV1] = []

    for level, heading, content in sections:
        if level < 2 or not heading or not content:
            continue
        h_low = heading.lower()
        if h_low in {"overview", "intro", "introduction", "table of contents", "template"}:
            continue
        conditions = extract_predicates_s0(content, fallback_slug=_slugify(heading))
        first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), heading)
        short_hash = hashlib.sha256(f"{rel_path}|{heading.lower()}".encode("utf-8")).hexdigest()[:8]
        hypothesis_id = f"graveyard-{_slugify(heading, max_len=24)}-{short_hash}"
        ideas.append(
            ReopenIdeaV1(
                hypothesis_id=hypothesis_id,
                title=heading,
                source_kind="graveyard",
                source_path=rel_path,
                line_number=1,
                description=first_line,
                reason_deferred=f"Archived in graveyard note {rel_path}",
                conditions=conditions,
                tags=("graveyard", "deferred", "intake"),
                proposed_wave_action=f"Revisit graveyard idea '{heading}' from {rel_path}.",
                extraction_mode="s0_deterministic",
            )
        )
    return ideas


def _collapse_text(value: Any, max_len: int = 200) -> str:
    if not isinstance(value, str):
        return ""
    collapsed = re.sub(r"\s+", " ", value).strip()
    if max_len > 0 and len(collapsed) > max_len:
        return collapsed[: max_len - 3].rstrip() + "..."
    return collapsed


def _extract_graveyard_jsonl_ideas(path: Path, repo_root: Path) -> list[ReopenIdeaV1]:
    """Parse real JSONL graveyard records (e.g. ``.ops/graveyard.jsonl``)."""
    text = _read_text_safe(path)
    if not text:
        return []
    rel_path = _rel_posix(path, repo_root)
    ideas: list[ReopenIdeaV1] = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue

        # Skip explicitly superseded or inactive records.
        if rec.get("superseded_by"):
            continue
        if rec.get("active") is False:
            continue
        status_val = str(rec.get("status") or rec.get("state") or "").strip().lower()
        if status_val in _INACTIVE_GRAVEYARD_STATUSES:
            continue

        rec_id = (
            _collapse_text(rec.get("scar_id"), max_len=80)
            or _collapse_text(rec.get("id"), max_len=80)
            or f"line_{lineno}"
        )
        raw_title = (
            _collapse_text(rec.get("title"), max_len=160)
            or _collapse_text(rec.get("symptom"), max_len=160)
            or _collapse_text(rec.get("symptom_pattern"), max_len=160)
            or _collapse_text(rec.get("summary"), max_len=160)
            or rec_id
        )
        reason_text = (
            _collapse_text(rec.get("reason"), max_len=240)
            or _collapse_text(rec.get("symptom"), max_len=240)
            or _collapse_text(rec.get("rejection_reason"), max_len=240)
            or _collapse_text(rec.get("antibody_advice"), max_len=240)
            or f"Archived in {rel_path}:{lineno}"
        )
        description = (
            _collapse_text(rec.get("do_instead"), max_len=240)
            or _collapse_text(rec.get("antibody_advice"), max_len=240)
            or reason_text
        )
        expiry_raw = rec.get("expires_utc") or rec.get("valid_to")
        expiry_utc = expiry_raw.strip() if isinstance(expiry_raw, str) and expiry_raw.strip() else None

        predicate_parts = [
            raw_title,
            str(rec.get("reason") or ""),
            str(rec.get("do_instead") or ""),
            str(rec.get("antibody_advice") or ""),
            str(rec.get("symptom") or ""),
            str(rec.get("reopen_when") or ""),
        ]
        conditions = extract_predicates_s0(
            "\n".join(p for p in predicate_parts if p),
            fallback_slug=_slugify(rec_id, max_len=32),
        )

        tags_list: list[str] = ["graveyard", "deferred", "intake"]
        raw_tags = rec.get("tags")
        if isinstance(raw_tags, list):
            for tag in raw_tags:
                if isinstance(tag, str) and tag.strip() and tag.strip() not in tags_list:
                    tags_list.append(tag.strip())
        source_val = rec.get("source")
        if isinstance(source_val, str) and source_val.strip():
            src_tag = f"source:{source_val.strip()}"
            if src_tag not in tags_list:
                tags_list.append(src_tag)

        fp_src = f"{rel_path}|{rec_id}|{rec.get('fingerprint', '')}"
        short_hash = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:8]
        hypothesis_id = f"graveyard-{_slugify(rec_id, max_len=28)}-{short_hash}"
        proposed_action = (
            _collapse_text(rec.get("do_instead"), max_len=200)
            or _collapse_text(rec.get("antibody_advice"), max_len=200)
            or f"Revisit graveyard record '{raw_title[:80]}' from {rel_path}:{lineno}."
        )

        ideas.append(
            ReopenIdeaV1(
                hypothesis_id=hypothesis_id,
                title=raw_title,
                source_kind="graveyard",
                source_path=rel_path,
                line_number=lineno,
                description=description,
                reason_deferred=reason_text,
                conditions=conditions,
                tags=tuple(tags_list),
                proposed_wave_action=proposed_action,
                expiry_utc=expiry_utc,
                extraction_mode="s0_deterministic",
            )
        )
    return ideas


def mine_graveyard_notes(repo_root: Path) -> tuple[list[ReopenIdeaV1], int]:
    """Mine graveyard notes from ``docs/graveyard/``, ``*graveyard*.md``, and ``.ops/graveyard.jsonl``."""
    root = Path(repo_root).resolve()
    md_candidates: set[Path] = set()
    jsonl_candidates: set[Path] = set()

    for rel_dir in _GRAVEYARD_DIRS:
        g_dir = root / rel_dir
        if g_dir.is_dir():
            for path in g_dir.rglob("*"):
                if not path.is_file():
                    continue
                suf = path.suffix.lower()
                if suf in _DOC_EXTENSIONS:
                    md_candidates.add(path.resolve())
                elif suf == ".jsonl":
                    jsonl_candidates.add(path.resolve())
    for rel_jsonl in _GRAVEYARD_JSONL_PATHS:
        j_path = root / rel_jsonl
        if j_path.is_file():
            jsonl_candidates.add(j_path.resolve())
    for base in (root, root / "docs"):
        if not base.is_dir():
            continue
        for path in base.iterdir():
            if not path.is_file() or "graveyard" not in path.name.lower():
                continue
            suf = path.suffix.lower()
            if suf in _DOC_EXTENSIONS:
                md_candidates.add(path.resolve())
            elif suf == ".jsonl":
                jsonl_candidates.add(path.resolve())

    ideas: list[ReopenIdeaV1] = []
    for path in sorted(md_candidates):
        ideas.extend(_extract_graveyard_ideas(path, root))
    for path in sorted(jsonl_candidates):
        ideas.extend(_extract_graveyard_jsonl_ideas(path, root))
    return ideas, len(md_candidates) + len(jsonl_candidates)


def _refine_with_s2(
    idea: ReopenIdeaV1,
    client: Any,
    *,
    model: str = DEFAULT_S2_MODEL,
) -> tuple[ReopenIdeaV1, bool]:
    """Optionally refine predicates using ``:floor`` DeepSeek S2.

    Returns ``(idea, refined_ok)``. Fails open to the deterministic S0 idea.
    """
    prompt = (
        "Extract falsifiable quantitative or capability unlock predicates for this deferred "
        "engineering idea. Return ONLY a JSON object with key 'conditions' containing a list "
        "of objects with keys: metric_key (snake_case), operator (one of <, <=, >, >=, ==, !=, "
        "contains), threshold (number, boolean, or string), unit (string), description (string).\n\n"
        f"Source: {idea.source_kind} ({idea.source_path})\n"
        f"Title: {idea.title}\n"
        f"Reason deferred: {idea.reason_deferred}\n"
        f"Description: {idea.description}\n"
    )
    try:
        res = client.ask_json(prompt, model=model, temperature=0.0, max_tokens=None)
    except Exception:
        return idea, False

    if not getattr(res, "ok", False):
        return idea, False
    parsed = getattr(res, "parsed_json", None)
    if not isinstance(parsed, dict):
        return idea, False
    raw_conds = parsed.get("conditions")
    if not isinstance(raw_conds, list) or not raw_conds:
        return idea, False

    validated: list[TriggerCondition] = []
    for item in raw_conds:
        if not isinstance(item, dict):
            continue
        try:
            cond = TriggerCondition.from_dict(item)
            validated.append(cond)
        except (KeyError, TypeError, ValueError):
            continue

    if not validated:
        return idea, False

    refined = ReopenIdeaV1(
        hypothesis_id=idea.hypothesis_id,
        title=idea.title,
        source_kind=idea.source_kind,
        source_path=idea.source_path,
        line_number=idea.line_number,
        description=idea.description,
        reason_deferred=idea.reason_deferred,
        blocker=idea.blocker,
        conditions=tuple(validated),
        tags=idea.tags,
        proposed_wave_action=idea.proposed_wave_action,
        expiry_utc=idea.expiry_utc,
        extraction_mode="s2_deepseek_floor",
        intake_fingerprint=idea.intake_fingerprint,
    )
    return refined, True


def _resolve_optional_s2_client(use_s2: bool, s2_client: Any | None) -> tuple[Any | None, bool]:
    """Return ``(client, s2_enabled)`` without failing if offline or unconfigured."""
    if not use_s2:
        return None, False
    if s2_client is not None:
        return s2_client, True
    try:
        from fractalpus.intel.openrouter_client import OpenRouterClient, resolve_openrouter_key

        if not resolve_openrouter_key():
            return None, False
        return OpenRouterClient(default_model=DEFAULT_S2_MODEL, fail_open=True), True
    except Exception:
        return None, False


def _mine_repo_ideas_with_dedup(
    repo_root: Path,
) -> tuple[list[ReopenIdeaV1], int, dict[str, int], int, list[str]]:
    """Run all deterministic S0 miners with intra-batch and cross-source deduplication."""
    adr_ideas, adr_scanned = mine_adr_files(repo_root)
    todo_ideas, todo_scanned = mine_todo_blocked(repo_root)
    graveyard_ideas, graveyard_scanned = mine_graveyard_notes(repo_root)

    deduped: list[ReopenIdeaV1] = []
    seen_ids: set[str] = set()
    seen_fps: set[str] = set()
    seen_norm_keys: set[str] = set()
    seen_cross_keys: set[str] = set()
    intra_dup_count = 0
    intra_dup_fps: list[str] = []

    for idea in (*adr_ideas, *todo_ideas, *graveyard_ideas):
        norm_key = _normalized_idea_key(idea.title, idea.source_kind, idea.blocker)
        cross_key = _cross_source_dedup_key(idea.title, idea.blocker)
        if (
            idea.hypothesis_id in seen_ids
            or idea.intake_fingerprint in seen_fps
            or norm_key in seen_norm_keys
            or cross_key in seen_cross_keys
        ):
            intra_dup_count += 1
            if idea.intake_fingerprint:
                intra_dup_fps.append(idea.intake_fingerprint)
            continue
        seen_ids.add(idea.hypothesis_id)
        seen_fps.add(idea.intake_fingerprint)
        seen_norm_keys.add(norm_key)
        seen_cross_keys.add(cross_key)
        deduped.append(idea)

    source_counts = {
        "adr": sum(1 for i in deduped if i.source_kind == "adr"),
        "todo_blocked": sum(1 for i in deduped if i.source_kind == "todo_blocked"),
        "graveyard": sum(1 for i in deduped if i.source_kind == "graveyard"),
    }
    return (
        deduped,
        adr_scanned + todo_scanned + graveyard_scanned,
        source_counts,
        intra_dup_count,
        intra_dup_fps,
    )


def mine_repo_ideas(repo_root: Path) -> tuple[list[ReopenIdeaV1], int, dict[str, int]]:
    """Run all deterministic S0 miners against ``repo_root``."""
    deduped, scanned, source_counts, _dup_count, _dup_fps = _mine_repo_ideas_with_dedup(repo_root)
    return deduped, scanned, source_counts


def _ingest_reopen_ideas_with_dedup(
    repo_root: Path,
    ideas: Sequence[ReopenIdeaV1],
    *,
    store_path: str | Path | None = None,
    dry_run: bool = False,
    now_utc: str | None = None,
) -> tuple[int, int, str, list[str]]:
    """Idempotently ingest mined ideas, returning skipped duplicate fingerprints."""
    now = now_utc or utc_now_iso()
    reg = ReopenRadarRegistry(store_path=store_path, repo_root=Path(repo_root).resolve())
    existing_ids: set[str] = set()
    existing_fps: set[str] = set()
    existing_norm_keys: set[str] = set()
    existing_cross_keys: set[str] = set()
    for hyp in reg.list_all():
        existing_ids.add(hyp.hypothesis_id)
        fp = hyp.metadata.get("intake_fingerprint")
        if isinstance(fp, str) and fp:
            existing_fps.add(fp)
        source_kind = str(hyp.metadata.get("source_kind") or "")
        blocker = str(hyp.metadata.get("blocker") or "")
        existing_norm_keys.add(_normalized_idea_key(hyp.title, source_kind, blocker))
        existing_cross_keys.add(_cross_source_dedup_key(hyp.title, blocker))

    ingested = 0
    skipped = 0
    skipped_fps: list[str] = []
    for idea in ideas:
        norm_key = _normalized_idea_key(idea.title, idea.source_kind, idea.blocker)
        cross_key = _cross_source_dedup_key(idea.title, idea.blocker)
        if (
            idea.hypothesis_id in existing_ids
            or idea.intake_fingerprint in existing_fps
            or norm_key in existing_norm_keys
            or cross_key in existing_cross_keys
        ):
            skipped += 1
            if idea.intake_fingerprint:
                skipped_fps.append(idea.intake_fingerprint)
            continue
        if not dry_run:
            reg.register(idea.to_hypothesis(now_utc=now))
        existing_ids.add(idea.hypothesis_id)
        existing_fps.add(idea.intake_fingerprint)
        existing_norm_keys.add(norm_key)
        existing_cross_keys.add(cross_key)
        ingested += 1

    return ingested, skipped, str(reg.store_path), skipped_fps


def ingest_reopen_ideas(
    repo_root: Path,
    ideas: Sequence[ReopenIdeaV1],
    *,
    store_path: str | Path | None = None,
    dry_run: bool = False,
    now_utc: str | None = None,
) -> tuple[int, int, str]:
    """Idempotently ingest mined ideas into ``.ops/reopen_radar.jsonl``.

    Returns ``(ingested_count, skipped_existing_count, resolved_store_path)``.
    Existing entries (matched by ``hypothesis_id``, ``intake_fingerprint``,
    normalized ``(title, source_kind, blocker)``, or cross-source
    ``(title, blocker)``) are never duplicated or overwritten.
    """
    ingested, skipped, resolved_store, _skipped_fps = _ingest_reopen_ideas_with_dedup(
        repo_root,
        ideas,
        store_path=store_path,
        dry_run=dry_run,
        now_utc=now_utc,
    )
    return ingested, skipped, resolved_store


def scan_and_ingest(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    use_s2: bool = True,
    s2_client: Any | None = None,
    s2_model: str = DEFAULT_S2_MODEL,
    dry_run: bool = False,
    now_utc: str | None = None,
) -> IntakeReport:
    """Scan ``repo_root``, optionally refine with S2, and idempotently ingest."""
    root = Path(repo_root).resolve()
    now = now_utc or utc_now_iso()
    mined, scanned_files, source_counts, intra_dup_count, intra_dup_fps = (
        _mine_repo_ideas_with_dedup(root)
    )

    client, s2_enabled = _resolve_optional_s2_client(use_s2, s2_client)
    s2_refined = 0
    s2_fallback = 0
    final_ideas: list[ReopenIdeaV1] = []

    if client is not None and mined:
        for idea in mined:
            refined, ok = _refine_with_s2(idea, client, model=s2_model)
            final_ideas.append(refined)
            if ok:
                s2_refined += 1
            else:
                s2_fallback += 1
    else:
        final_ideas = mined

    ingested, skipped, resolved_store, skipped_fps = _ingest_reopen_ideas_with_dedup(
        root,
        final_ideas,
        store_path=store_path,
        dry_run=dry_run,
        now_utc=now,
    )
    dedup_fps = tuple(sorted(set(intra_dup_fps) | set(skipped_fps)))

    return IntakeReport(
        repo_root=str(root),
        store_path=resolved_store,
        evaluated_at_utc=now,
        scanned_files=scanned_files,
        mined_count=len(final_ideas),
        ingested_count=ingested,
        skipped_existing_count=skipped,
        s2_enabled=s2_enabled,
        s2_refined_count=s2_refined,
        s2_fallback_count=s2_fallback,
        source_counts=source_counts,
        hypothesis_ids=tuple(i.hypothesis_id for i in final_ideas),
        ideas=tuple(final_ideas),
        dry_run=dry_run,
        duplicate_filtered_count=intra_dup_count + skipped,
        deduplicated_fingerprints=dedup_fps,
    )


def compile_ideas_to_blueprints(
    ideas_or_report: Sequence[ReopenIdeaV1] | IntakeReport,
    *,
    max_turns: int | None = None,
    redact_egress: bool = True,
) -> list[Any]:
    """Compile mined ``ReopenIdeaV1`` items into distill-mind blueprint receipts."""
    from fractalpus.pilots.distill_mind.blueprint_compiler import (
        compile_blueprint_from_reopen_idea,
    )

    ideas = ideas_or_report.ideas if isinstance(ideas_or_report, IntakeReport) else ideas_or_report
    return [
        compile_blueprint_from_reopen_idea(
            idea,
            max_turns=max_turns,
            redact_egress=redact_egress,
        )
        for idea in ideas
    ]


def status_summary(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    include_unhollow: bool = False,
) -> dict[str, Any]:
    """Return status summary of ingested Reopen Ideas in the Reopen Radar store."""
    root = Path(repo_root).resolve()
    reg = ReopenRadarRegistry(store_path=store_path, repo_root=root)
    base = reg.status_summary()
    intake_items = [
        h for h in reg.list_all() if h.metadata.get("schema_version") == "ReopenIdeaV1"
    ]
    by_source: dict[str, int] = {"adr": 0, "todo_blocked": 0, "graveyard": 0}
    for hyp in intake_items:
        sk = str(hyp.metadata.get("source_kind", ""))
        if sk in by_source:
            by_source[sk] += 1
    update: dict[str, Any] = {
        "ok": True,
        "action": "status",
        "repo_root": str(root),
        "store_rel": DEFAULT_STORE_REL,
        "intake_count": len(intake_items),
        "intake_by_source": by_source,
    }
    if include_unhollow:
        unhollow_report = scan_unhollow(root)
        update["unhollow_summary"] = {
            "scanned_files": unhollow_report.scanned_files,
            "hollow_stubs": len(unhollow_report.hollow_stubs),
            "zero_caller_modules": len(unhollow_report.zero_caller_modules),
            "duplicate_implementations": len(unhollow_report.duplicate_implementations),
        }
    base.update(update)
    return base


__all__ = [
    "DEFAULT_S2_MODEL",
    "IntakeReport",
    "ReopenIdeaV1",
    "compile_ideas_to_blueprints",
    "compute_intake_fingerprint",
    "extract_predicates_s0",
    "ingest_reopen_ideas",
    "mine_adr_files",
    "mine_graveyard_notes",
    "mine_repo_ideas",
    "mine_todo_blocked",
    "scan_and_ingest",
    "status_summary",
]
