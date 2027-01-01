"""Automated living-issue spec-to-code drift detector (FI-2 #8948).

Parses repository-relative file references from living GitHub issue bodies and
compares them against an actual repository root or an explicit collection of
existing paths.

Open issues distinguish between:
- stale references (``claimed_paths`` or ``test_paths`` that do not exist), which
  report ``severity="medium"`` and ``drifted=True``; and
- ``new-module:``-annotated paths that do not exist yet, which represent
  expected unstarted work and report ``severity="low"`` with ``drifted=False``
  (when no stale references are present).

Closed issues (``closed``, ``done``, ``merged``, ``resolved``) treat any
missing claimed, new-module, or test path as drift:
- missing both code/new-module paths and test paths -> ``severity="critical"``;
- missing only code/new-module paths or only test paths -> ``severity="high"``.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION: str = "fi2.spec_code_drift_detector.v1"
CLOSED_STATES: frozenset[str] = frozenset({"closed", "done", "merged", "resolved"})

_KNOWN_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".rs",
    ".ts",
    ".js",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".md",
    ".sh",
    ".blood",
)
_EXT_PATTERN = "|".join(re.escape(ext) for ext in _KNOWN_EXTENSIONS)

_NEW_MODULE_RE = re.compile(
    r"new-module:\s*`?([^\s`,;()]+)`?",
    re.IGNORECASE,
)
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(.+)$", re.MULTILINE)
_PATH_TOKEN_RE = re.compile(rf"[A-Za-z0-9_./\\-]+(?:{_EXT_PATTERN})\b")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_URL_PREFIXES: tuple[str, ...] = ("http://", "https://", "mailto:", "file://")
_TEST_FILE_RE = re.compile(r"^(?:test_.*\.py|.*_test\.py)$")


def _normalize_rel_path(raw: str) -> str:
    """Normalize a repo-relative path to forward slashes without leading ``./``."""
    cleaned = raw.strip().replace("\\", "/")
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _is_test_path(path: str) -> bool:
    """Return True if ``path`` lives under ``tests/`` or matches ``test_*.py`` / ``*_test.py``."""
    norm = _normalize_rel_path(path)
    if norm.startswith("tests/"):
        return True
    basename = PurePosixPath(norm).name
    return bool(_TEST_FILE_RE.match(basename))


def _is_valid_repo_rel_path(raw: str) -> bool:
    """Filter out URLs, globs, ellipses, absolute paths, and non-file tokens."""
    stripped = raw.strip()
    if not stripped:
        return False
    lower = stripped.lower()
    if lower.startswith(_URL_PREFIXES):
        return False
    if any(ch in stripped for ch in ("*", "?", "[", "]")):
        return False
    if "..." in stripped:
        return False
    if stripped.startswith(("/", "\\")):
        return False
    if _WINDOWS_DRIVE_RE.match(stripped):
        return False

    norm = _normalize_rel_path(stripped)
    if not norm or norm.endswith("/"):
        return False
    if not any(norm.endswith(ext) for ext in _KNOWN_EXTENSIONS):
        return False
    if "/" in norm:
        return True
    basename = PurePosixPath(norm).name
    return bool(_TEST_FILE_RE.match(basename))


def _clean_candidate(raw: str) -> str:
    return raw.strip().strip("`'\"").rstrip(".,;:)'\"")


def _extract_paths_from_body(
    body: str,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Extract ``(claimed_paths, test_paths, new_module_paths)`` from markdown body."""
    if not body:
        return (), (), ()

    new_modules: set[str] = set()
    other_paths: set[str] = set()

    for match in _NEW_MODULE_RE.finditer(body):
        candidate = _clean_candidate(match.group(1))
        if _is_valid_repo_rel_path(candidate):
            new_modules.add(_normalize_rel_path(candidate))

    for match in _BACKTICK_RE.finditer(body):
        span = match.group(1).strip()
        if span.lower().startswith("new-module:"):
            continue
        for token_match in _PATH_TOKEN_RE.finditer(span):
            candidate = _clean_candidate(token_match.group(0))
            if _is_valid_repo_rel_path(candidate):
                other_paths.add(_normalize_rel_path(candidate))

    for line_match in _BULLET_LINE_RE.finditer(body):
        line_text = line_match.group(1)
        scrubbed = _NEW_MODULE_RE.sub("", line_text)
        for token_match in _PATH_TOKEN_RE.finditer(scrubbed):
            candidate = _clean_candidate(token_match.group(0))
            if _is_valid_repo_rel_path(candidate):
                other_paths.add(_normalize_rel_path(candidate))

    other_paths -= new_modules
    test_paths = sorted(p for p in other_paths if _is_test_path(p))
    claimed_paths = sorted(p for p in other_paths if not _is_test_path(p))
    return tuple(claimed_paths), tuple(test_paths), tuple(sorted(new_modules))


def _normalize_path_tuple(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, (str, bytes)):
        items = [str(values)]
    elif isinstance(values, Collection):
        items = [str(item) for item in values]
    else:
        return ()
    return tuple(sorted({_normalize_rel_path(item) for item in items if item and str(item).strip()}))


@dataclass(frozen=True)
class IssueSpecSnapshot:
    """Normalized snapshot of file references declared by a living issue."""

    number: int
    title: str = ""
    state: str = "open"
    body: str = ""
    claimed_paths: tuple[str, ...] = ()
    test_paths: tuple[str, ...] = ()
    new_module_paths: tuple[str, ...] = ()
    repo: str = ""

    @property
    def is_closed(self) -> bool:
        return self.state.strip().lower() in CLOSED_STATES

    @property
    def all_referenced_paths(self) -> tuple[str, ...]:
        return tuple(
            sorted(set(self.claimed_paths) | set(self.test_paths) | set(self.new_module_paths))
        )

    @classmethod
    def from_body(
        cls,
        number: int,
        body: str,
        *,
        title: str = "",
        state: str = "open",
        repo: str = "",
    ) -> IssueSpecSnapshot:
        claimed, tests, new_modules = _extract_paths_from_body(body)
        return cls(
            number=int(number),
            title=title,
            state=state,
            body=body,
            claimed_paths=claimed,
            test_paths=tests,
            new_module_paths=new_modules,
            repo=repo,
        )

    @classmethod
    def from_issue_dict(cls, data: Mapping[str, Any]) -> IssueSpecSnapshot:
        number = int(data.get("number", 0) or 0)
        title = str(data.get("title", "") or "")
        raw_state = data.get("state")
        if raw_state is None or str(raw_state).strip() == "":
            raw_state = data.get("status", "open")
        state = str(raw_state or "open")
        body = str(data.get("body", "") or "")
        repo = str(data.get("repo", "") or "")

        parsed_claimed, parsed_tests, parsed_new = _extract_paths_from_body(body)
        explicit_claimed = _normalize_path_tuple(data.get("claimed_paths"))
        explicit_tests = _normalize_path_tuple(data.get("test_paths"))
        explicit_new = _normalize_path_tuple(data.get("new_module_paths"))

        new_module_set = set(parsed_new) | set(explicit_new)
        test_set = (set(parsed_tests) | set(explicit_tests)) - new_module_set
        claimed_set = (set(parsed_claimed) | set(explicit_claimed)) - new_module_set - test_set

        return cls(
            number=number,
            title=title,
            state=state,
            body=body,
            claimed_paths=tuple(sorted(claimed_set)),
            test_paths=tuple(sorted(test_set)),
            new_module_paths=tuple(sorted(new_module_set)),
            repo=repo,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "state": self.state,
            "body": self.body,
            "claimed_paths": list(self.claimed_paths),
            "test_paths": list(self.test_paths),
            "new_module_paths": list(self.new_module_paths),
            "repo": self.repo,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IssueSpecSnapshot:
        return cls(
            number=int(data.get("number", 0) or 0),
            title=str(data.get("title", "") or ""),
            state=str(data.get("state", "open") or "open"),
            body=str(data.get("body", "") or ""),
            claimed_paths=_normalize_path_tuple(data.get("claimed_paths")),
            test_paths=_normalize_path_tuple(data.get("test_paths")),
            new_module_paths=_normalize_path_tuple(data.get("new_module_paths")),
            repo=str(data.get("repo", "") or ""),
        )


@dataclass(frozen=True)
class SpecDriftReport:
    """Result of comparing an :class:`IssueSpecSnapshot` against repo paths."""

    issue_number: int
    issue_state: str
    drifted: bool
    missing_paths: tuple[str, ...] = ()
    missing_tests: tuple[str, ...] = ()
    stale_references: tuple[str, ...] = ()
    pending_new_modules: tuple[str, ...] = ()
    severity: str = "none"
    checked_at_utc: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_number": self.issue_number,
            "issue_state": self.issue_state,
            "drifted": self.drifted,
            "missing_paths": list(self.missing_paths),
            "missing_tests": list(self.missing_tests),
            "stale_references": list(self.stale_references),
            "pending_new_modules": list(self.pending_new_modules),
            "severity": self.severity,
            "checked_at_utc": self.checked_at_utc,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpecDriftReport:
        return cls(
            issue_number=int(data.get("issue_number", 0) or 0),
            issue_state=str(data.get("issue_state", "open") or "open"),
            drifted=bool(data.get("drifted", False)),
            missing_paths=_normalize_path_tuple(data.get("missing_paths")),
            missing_tests=_normalize_path_tuple(data.get("missing_tests")),
            stale_references=_normalize_path_tuple(data.get("stale_references")),
            pending_new_modules=_normalize_path_tuple(data.get("pending_new_modules")),
            severity=str(data.get("severity", "none") or "none"),
            checked_at_utc=str(data.get("checked_at_utc", "") or ""),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION) or SCHEMA_VERSION),
        )


def _build_path_exists_fn(repo_root_or_paths: Path | str | Collection[str]):
    if isinstance(repo_root_or_paths, (Path, str)):
        root = Path(repo_root_or_paths)

        def _exists_on_disk(rel: str) -> bool:
            return (root / _normalize_rel_path(rel)).exists()

        return _exists_on_disk

    normalized_set = {_normalize_rel_path(p) for p in repo_root_or_paths}

    def _exists_in_collection(rel: str) -> bool:
        return _normalize_rel_path(rel) in normalized_set

    return _exists_in_collection


def detect_spec_to_code_drift(
    snapshot_or_issue: IssueSpecSnapshot | Mapping[str, Any],
    repo_root_or_paths: Path | str | Collection[str],
    *,
    now_utc: datetime | None = None,
) -> SpecDriftReport:
    """Compare a living issue snapshot or dict against a repo root or path collection.

    For open issues, missing ``new_module_paths`` are classified as
    ``pending_new_modules`` (expected unstarted work): if no stale references
    exist, ``severity="low"`` and ``drifted=False``. Missing ``claimed_paths``
    or ``test_paths`` on open issues yield ``severity="medium"`` and
    ``drifted=True``.

    For closed issues, any missing ``claimed_paths``, ``new_module_paths``, or
    ``test_paths`` is treated as drift: ``severity="critical"`` when both code
    and test paths are missing, and ``severity="high"`` when only one category
    is missing.
    """
    snapshot = (
        snapshot_or_issue
        if isinstance(snapshot_or_issue, IssueSpecSnapshot)
        else IssueSpecSnapshot.from_issue_dict(snapshot_or_issue)
    )
    exists = _build_path_exists_fn(repo_root_or_paths)

    missing_claimed = [p for p in snapshot.claimed_paths if not _is_test_path(p) and not exists(p)]
    missing_new = [p for p in snapshot.new_module_paths if not exists(p)]
    missing_t = [p for p in snapshot.test_paths if not exists(p)]

    if snapshot.is_closed:
        missing_paths = tuple(sorted(set(missing_claimed) | set(missing_new)))
        missing_tests = tuple(sorted(missing_t))
        stale_references = tuple(sorted(set(missing_paths) | set(missing_tests)))
        pending_new_modules: tuple[str, ...] = ()
        if missing_paths and missing_tests:
            severity = "critical"
            drifted = True
        elif missing_paths or missing_tests:
            severity = "high"
            drifted = True
        else:
            severity = "none"
            drifted = False
    else:
        missing_paths = tuple(sorted(missing_claimed))
        missing_tests = tuple(sorted(missing_t))
        stale_references = tuple(sorted(set(missing_paths) | set(missing_tests)))
        pending_new_modules = tuple(sorted(missing_new))
        if stale_references:
            severity = "medium"
            drifted = True
        elif pending_new_modules:
            severity = "low"
            drifted = False
        else:
            severity = "none"
            drifted = False

    checked_at_utc = (now_utc or datetime.now(timezone.utc)).isoformat()
    return SpecDriftReport(
        issue_number=snapshot.number,
        issue_state=snapshot.state,
        drifted=drifted,
        missing_paths=missing_paths,
        missing_tests=missing_tests,
        stale_references=stale_references,
        pending_new_modules=pending_new_modules,
        severity=severity,
        checked_at_utc=checked_at_utc,
        schema_version=SCHEMA_VERSION,
    )


def detect_batch_spec_drift(
    issues: Sequence[IssueSpecSnapshot | Mapping[str, Any]],
    repo_root_or_paths: Path | str | Collection[str],
    *,
    now_utc: datetime | None = None,
) -> tuple[SpecDriftReport, ...]:
    """Run :func:`detect_spec_to_code_drift` over a sequence of issues."""
    return tuple(
        detect_spec_to_code_drift(issue, repo_root_or_paths, now_utc=now_utc)
        for issue in issues
    )


from fractalpus.memory_cells.living_issue_sync_verifier import (
    LivingIssueSyncRecord,
    MultiRepoSyncReport,
    verify_living_issue_memory_sync,
)


def verify_spec_and_memory_sync(
    issues: Sequence[IssueSpecSnapshot | Mapping[str, Any]],
    sync_records: Sequence[LivingIssueSyncRecord | Mapping[str, Any]],
    repo_root_or_paths: Path | str | Collection[str],
    *,
    now_utc: datetime | None = None,
) -> tuple[tuple[SpecDriftReport, ...], MultiRepoSyncReport]:
    """Run spec-to-code drift detection alongside multi-repo living-issue sync verification."""
    drift_reports = detect_batch_spec_drift(issues, repo_root_or_paths, now_utc=now_utc)
    sync_report = verify_living_issue_memory_sync(sync_records, now_utc=now_utc)
    return drift_reports, sync_report


__all__ = [
    "CLOSED_STATES",
    "SCHEMA_VERSION",
    "IssueSpecSnapshot",
    "LivingIssueSyncRecord",
    "MultiRepoSyncReport",
    "SpecDriftReport",
    "detect_batch_spec_drift",
    "detect_spec_to_code_drift",
    "verify_living_issue_memory_sync",
    "verify_spec_and_memory_sync",
]
