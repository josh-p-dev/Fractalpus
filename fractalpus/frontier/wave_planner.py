"""Cross-Layer Wave Conflict & Topology Planner (Pure Python 3.10+ stdlib).

Unifies three repository signals into a single deterministic, mechanically verified
disjoint wave plan ready for ``org_bus launch``:

1. Exact & wildcard glob overlap checks (including not-yet-created files).
2. AST/symbol coupling (warm read-only ``code_graph.db`` or cold scoped AST scan).
3. Git co-change mining (single bounded ``git log`` pass with Jaccard + lift score).

Every output contract is a frozen dataclass with ``.to_dict()``, and the generated
``bus_manifest`` conforms strictly to ``org_bus._LAUNCH_MANIFEST_ALLOWED_KEYS``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "fractalpus.frontier.wave_plan.v1"


def _extract_sniper_max_files(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    for section in ("topology", "adaptive_topology"):
        sec = data.get(section)
        if not isinstance(sec, dict):
            continue
        raw = sec.get("sniper_max_files")
        if isinstance(raw, bool):
            continue
        if isinstance(raw, int) and raw >= 1:
            return int(raw)
        if isinstance(raw, str):
            s = raw.strip()
            if s.isdigit():
                val = int(s)
                if val >= 1:
                    return val
    return None


def _load_canonical_sniper_max_files_default() -> int:
    from fractalpus._paths import get_plugin_root

    cfg_path = get_plugin_root() / "fractalpus.config.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {cfg_path}, got {type(data).__name__}")
    val = _extract_sniper_max_files(data)
    if val is not None:
        return val
    raise ValueError(
        f"Missing or invalid positive integer sniper_max_files in {cfg_path} "
        "(expected under 'topology' or 'adaptive_topology')."
    )


def __getattr__(name: str) -> Any:
    if name == "SNIPER_MAX_FILES_DEFAULT":
        return _load_canonical_sniper_max_files_default()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_IGNORED_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_URL_RE = re.compile(r"^(?:https?|ftp|mailto):", re.IGNORECASE)
_REPO_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])"
    r"((?:fractalpus|scripts|tests|docs|hooks|pcp|skills|rules|schemas|\.github|benchmarks|assets|crates|src)"
    r"/[A-Za-z0-9_.*?\[\]/\\-]+)"
)
_KNOWN_FILE_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".md",
        ".json",
        ".toml",
        ".yml",
        ".yaml",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".sh",
        ".ps1",
        ".txt",
        ".cfg",
        ".ini",
    }
)
_KNOWN_ROOT_FILES: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        "README.md",
        "CHANGELOG.md",
        "pyproject.toml",
        "plugin.json",
        "hooks.json",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "Cargo.toml",
        "package.json",
        "conftest.py",
    }
)
_PRIORITY_RE = re.compile(r"^(?:priority[:_-]?)?(p[0-3])$", re.IGNORECASE)
_ROLE_PREFIX_RE = re.compile(r"^role[:_-](.+)$", re.IGNORECASE)
_NON_SLOT_CHARS_RE = re.compile(r"[^a-z0-9_]+")
_MODULE_CACHE: dict[str, tuple[int, int, Any]] = {}


# ---------------------------------------------------------------------------
# Frozen Dataclasses (Contracts)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateTask:
    """Normalized candidate unit of work considered by the wave planner."""

    task_id: str
    title: str
    files: tuple[str, ...]
    issue_number: int | None = None
    epic_number: int | None = None
    role: str = "builder"
    priority: str = "P1"
    tags: tuple[str, ...] = ()
    brief_file: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "files": list(self.files),
            "issue_number": self.issue_number,
            "epic_number": self.epic_number,
            "role": self.role,
            "priority": self.priority,
            "tags": list(self.tags),
            "brief_file": self.brief_file,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CouplingEdge:
    """Pairwise coupling evidence between two candidate tasks."""

    source_task: str
    target_task: str
    total_weight: float
    hard_conflict: bool
    direct_overlap_files: tuple[str, ...]
    ast_weight: float
    ast_shared_files: tuple[str, ...]
    cochange_weight: float
    cochange_pairs: tuple[tuple[str, str, float], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_task": self.source_task,
            "target_task": self.target_task,
            "total_weight": self.total_weight,
            "hard_conflict": self.hard_conflict,
            "direct_overlap_files": list(self.direct_overlap_files),
            "ast_weight": self.ast_weight,
            "ast_shared_files": list(self.ast_shared_files),
            "cochange_weight": self.cochange_weight,
            "cochange_pairs": [list(p) for p in self.cochange_pairs],
        }


@dataclass(frozen=True)
class PlannedLane:
    """Disjoint ownership lane ready for adaptive routing and launch."""

    slot: str
    title: str
    task_ids: tuple[str, ...]
    issue_numbers: tuple[int, ...]
    owned_globs: tuple[str, ...]
    resolved_files: tuple[str, ...]
    file_count: int
    subsystem_count: int
    topology_route: str
    topology_reason: str
    predicted_ci_path: str
    predicted_ci_reason: str
    predicted_shards: int
    predicted_pytest_targets: tuple[str, ...]
    internal_coupling_weight: float
    role: str
    brief_file: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "title": self.title,
            "task_ids": list(self.task_ids),
            "issue_numbers": list(self.issue_numbers),
            "owned_globs": list(self.owned_globs),
            "resolved_files": list(self.resolved_files),
            "file_count": self.file_count,
            "subsystem_count": self.subsystem_count,
            "topology_route": self.topology_route,
            "topology_reason": self.topology_reason,
            "predicted_ci_path": self.predicted_ci_path,
            "predicted_ci_reason": self.predicted_ci_reason,
            "predicted_shards": self.predicted_shards,
            "predicted_pytest_targets": list(self.predicted_pytest_targets),
            "internal_coupling_weight": self.internal_coupling_weight,
            "role": self.role,
            "brief_file": self.brief_file,
        }


@dataclass(frozen=True)
class WavePlanReportV1:
    """Complete deterministic output report of :func:`plan_wave`."""

    schema_version: str
    repo_root: str
    generated_utc: str
    elapsed_ms: float
    task_count: int
    lane_count: int
    glob_overlap_count: int
    cochange_commits_analyzed: int
    cochange_mode: str
    repo_graph_nodes: int
    coupling_edges: tuple[CouplingEdge, ...]
    lanes: tuple[PlannedLane, ...]
    bus_manifest: dict[str, Any]
    usl_summary: dict[str, Any]
    plan_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "generated_utc": self.generated_utc,
            "elapsed_ms": self.elapsed_ms,
            "task_count": self.task_count,
            "lane_count": self.lane_count,
            "glob_overlap_count": self.glob_overlap_count,
            "cochange_commits_analyzed": self.cochange_commits_analyzed,
            "cochange_mode": self.cochange_mode,
            "repo_graph_nodes": self.repo_graph_nodes,
            "coupling_edges": [edge.to_dict() for edge in self.coupling_edges],
            "lanes": [lane.to_dict() for lane in self.lanes],
            "bus_manifest": dict(self.bus_manifest),
            "usl_summary": dict(self.usl_summary),
            "plan_sha256": self.plan_sha256,
        }


# ---------------------------------------------------------------------------
# Path / Glob Normalization & Exact Intersection
# ---------------------------------------------------------------------------


def normalize_repo_glob(path_str: str) -> str:
    """Normalize a repository-relative path or glob pattern and reject unsafe forms.

    Raises:
        ValueError: If empty, contains a Windows drive prefix, or traverses via ``..``.
    """
    if not isinstance(path_str, str):
        raise ValueError(f"Expected string repo glob, got {type(path_str).__name__}")
    raw = path_str.strip().replace("\\", "/")
    if not raw:
        raise ValueError("Repo glob cannot be empty")
    if _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError(f"Repo glob cannot include a drive letter: {path_str!r}")
    if "\x00" in raw:
        raise ValueError(f"Repo glob cannot contain null bytes: {path_str!r}")

    norm = re.sub(r"/+", "/", raw)
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm or norm == ".":
        raise ValueError(f"Repo glob resolves to empty path: {path_str!r}")

    parts = norm.split("/")
    if ".." in parts:
        raise ValueError(f"Repo glob cannot contain '..' traversal: {path_str!r}")
    return norm


def _has_glob_meta(pattern: str) -> bool:
    return any(ch in pattern for ch in ("*", "?", "["))


def _is_broad_glob(pattern: str) -> bool:
    """Return True if a normalized glob spans multiple top-level subsystems."""
    parts = pattern.split("/")
    if pattern in {"**", "*"}:
        return True
    first = parts[0]
    return _has_glob_meta(first)


def _translate_char_class(pattern: str, idx: int) -> tuple[str, int]:
    """Translate a glob ``[...]`` class starting at ``idx`` into regex and end index."""
    n = len(pattern)
    j = idx + 1
    if j < n and pattern[j] in ("!", "^"):
        j += 1
    if j < n and pattern[j] == "]":
        j += 1
    while j < n and pattern[j] != "]":
        j += 1
    if j >= n:
        return re.escape(pattern[idx]), idx + 1
    stuff = pattern[idx + 1 : j]
    negated = False
    if stuff.startswith(("!", "^")):
        negated = True
        stuff = stuff[1:]
    stuff = stuff.replace("\\", "\\\\")
    if negated:
        return f"[^/{stuff}]", j + 1
    # Avoid matching '/' inside a single path segment character class
    return f"(?!/)([{stuff}])", j + 1


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a normalized repo glob (supporting ``**``, ``*``, ``?``, ``[...]``)."""
    n = len(pattern)
    i = 0
    out: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # Collapse consecutive '*'
                while i + 1 < n and pattern[i + 1] == "*":
                    i += 1
                if i + 1 < n and pattern[i + 1] == "/":
                    out.append("(?:.*/)?")
                    i += 2
                    continue
                if out and out[-1].endswith("/") and i + 1 == n:
                    # 'dir/**' matches dir contents (and nested subpaths)
                    out[-1] = out[-1][:-1]
                    out.append("(?:/.*)?")
                    i += 1
                    continue
                out.append(".*")
                i += 1
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            frag, i = _translate_char_class(pattern, i)
            out.append(frag)
        else:
            out.append(re.escape(ch))
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out))


@lru_cache(maxsize=1024)
def _compiled_glob(pattern: str) -> re.Pattern[str]:
    return _glob_to_regex(pattern)


def _tokenize_segment(seg: str) -> list[tuple[str, Any]]:
    """Tokenize a single glob path segment (no ``/``) into matcher atoms."""
    atoms: list[tuple[str, Any]] = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not atoms or atoms[-1][0] != "*":
                atoms.append(("*", None))
            i += 1
        elif ch == "?":
            atoms.append(("?", None))
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and seg[j] in ("!", "^"):
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                atoms.append(("lit", ch))
                i += 1
            else:
                body = seg[i + 1 : j]
                neg = False
                if body.startswith(("!", "^")):
                    neg = True
                    body = body[1:]
                chars: set[str] = set()
                k = 0
                while k < len(body):
                    if k + 2 < len(body) and body[k + 1] == "-":
                        lo, hi = ord(body[k]), ord(body[k + 2])
                        if lo <= hi:
                            chars.update(chr(c) for c in range(lo, hi + 1))
                        k += 3
                    else:
                        chars.add(body[k])
                        k += 1
                atoms.append(("cls", (neg, frozenset(chars))))
                i = j + 1
        else:
            atoms.append(("lit", ch))
            i += 1
    return atoms


def _atom_matches_char(atom: tuple[str, Any], ch: str) -> bool:
    kind, val = atom
    if kind == "?":
        return ch != "/"
    if kind == "lit":
        return ch == val
    if kind == "cls":
        neg, chars = val
        return (ch not in chars) if neg else (ch in chars)
    return False


def _atoms_can_share_char(a: tuple[str, Any], b: tuple[str, Any]) -> bool:
    ka, va = a
    kb, vb = b
    if ka == "?" or kb == "?":
        return True
    if ka == "lit" and kb == "lit":
        return va == vb
    if ka == "lit" and kb == "cls":
        return _atom_matches_char(b, va)
    if ka == "cls" and kb == "lit":
        return _atom_matches_char(a, vb)
    # Both are character classes
    neg_a, chars_a = va
    neg_b, chars_b = vb
    if not neg_a and not neg_b:
        return bool(chars_a & chars_b)
    if neg_a and neg_b:
        return True
    if neg_a and not neg_b:
        return bool(chars_b - chars_a)
    return bool(chars_a - chars_b)


def _segment_may_intersect(seg_a: str, seg_b: str) -> bool:
    """Return True iff there exists a non-empty or empty filename matching both segments."""
    if seg_a == seg_b:
        return True
    if not _has_glob_meta(seg_a) and not _has_glob_meta(seg_b):
        return False
    if not _has_glob_meta(seg_a):
        return bool(_compiled_glob(seg_b).match(seg_a))
    if not _has_glob_meta(seg_b):
        return bool(_compiled_glob(seg_a).match(seg_b))

    atoms_a = _tokenize_segment(seg_a)
    atoms_b = _tokenize_segment(seg_b)
    len_a, len_b = len(atoms_a), len(atoms_b)

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i < len_a and atoms_a[i][0] == "*":
            if dp(i + 1, j):
                return True
            if j < len_b:
                if atoms_b[j][0] == "*":
                    return dp(i, j + 1)
                return dp(i, j + 1)
            return False
        if j < len_b and atoms_b[j][0] == "*":
            if dp(i, j + 1):
                return True
            if i < len_a:
                return dp(i + 1, j)
            return False
        if i == len_a or j == len_b:
            return False
        return _atoms_can_share_char(atoms_a[i], atoms_b[j]) and dp(i + 1, j + 1)

    return dp(0, 0)


def _patterns_may_intersect(norm_a: str, norm_b: str) -> bool:
    """Check whether two normalized repo globs can match any common path."""
    if norm_a == norm_b:
        return True
    if norm_a == "**" or norm_b == "**":
        return True
    parts_a = norm_a.split("/")
    parts_b = norm_b.split("/")
    len_a, len_b = len(parts_a), len(parts_b)

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i < len_a and parts_a[i] == "**":
            if dp(i + 1, j):
                return True
            return j < len_b and dp(i, j + 1)
        if j < len_b and parts_b[j] == "**":
            if dp(i, j + 1):
                return True
            return i < len_a and dp(i + 1, j)
        if i == len_a or j == len_b:
            return False
        return _segment_may_intersect(parts_a[i], parts_b[j]) and dp(i + 1, j + 1)

    return dp(0, 0)


def _expand_glob_files(pattern: str, repo_files: Sequence[str] | None) -> list[str]:
    """Return existing repo files matched by ``pattern``, or empty list if none."""
    if not repo_files:
        return []
    if not _has_glob_meta(pattern):
        return [pattern] if pattern in repo_files else []
    rx = _compiled_glob(pattern)
    return [f for f in repo_files if rx.match(f)]


def _normalize_repo_files(repo_files: Sequence[str] | None) -> list[str] | None:
    if repo_files is None:
        return None
    out: list[str] = []
    for entry in repo_files:
        try:
            out.append(normalize_repo_glob(entry))
        except ValueError:
            continue
    return out


def globs_intersect(
    glob_a: str,
    glob_b: str,
    repo_files: Sequence[str] | None = None,
) -> bool:
    """Return True iff two repo-relative paths/globs can overlap on any file."""
    return _globs_intersect_norm(
        normalize_repo_glob(glob_a),
        normalize_repo_glob(glob_b),
        _normalize_repo_files(repo_files),
    )


def _globs_intersect_norm(
    norm_a: str,
    norm_b: str,
    norm_repo: Sequence[str] | None = None,
) -> bool:
    """Fast internal intersection check assuming already-normalized globs and repo_files."""
    if norm_a == norm_b:
        return True

    meta_a = _has_glob_meta(norm_a)
    meta_b = _has_glob_meta(norm_b)
    rx_a = _compiled_glob(norm_a)
    rx_b = _compiled_glob(norm_b)

    if norm_repo is not None:
        matched_a = {f for f in norm_repo if rx_a.match(f)}
        matched_b = {f for f in norm_repo if rx_b.match(f)}
        if matched_a & matched_b:
            return True
        if not meta_a and rx_b.match(norm_a):
            return True
        if not meta_b and rx_a.match(norm_b):
            return True
        if not meta_a and not meta_b:
            return False
        if matched_a and matched_b:
            return False
        return _patterns_may_intersect(norm_a, norm_b)

    if not meta_a and not meta_b:
        return False
    if not meta_a and rx_b.match(norm_a):
        return True
    if not meta_b and rx_a.match(norm_b):
        return True
    return _patterns_may_intersect(norm_a, norm_b)


# ---------------------------------------------------------------------------
# Candidate Task Parsing (Task Lists, Manifests, GitHub Issues)
# ---------------------------------------------------------------------------


def _dedupe_normalized_files(raw_files: Sequence[str], *, strict: bool = True) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in raw_files:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            norm = normalize_repo_glob(cleaned)
        except ValueError:
            if strict:
                raise
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out)


def _looks_like_repo_file(candidate: str) -> bool:
    if not candidate or " " in candidate or "\t" in candidate:
        return False
    if _URL_RE.match(candidate) or "@" in candidate or "://" in candidate:
        return False
    if _WINDOWS_DRIVE_RE.match(candidate):
        return False
    stripped = candidate.strip(".,;:()[]\"'<>")
    if not stripped or stripped.startswith("#"):
        return False
    if ".." in stripped.replace("\\", "/").split("/"):
        return False
    if stripped in _KNOWN_ROOT_FILES:
        return True
    if "/" in stripped:
        norm = stripped.replace("\\", "/").lstrip("./")
        top = norm.split("/", 1)[0]
        if top in {
            "fractalpus",
            "scripts",
            "tests",
            "docs",
            "hooks",
            "pcp",
            "skills",
            "rules",
            "schemas",
            ".github",
            "benchmarks",
            "assets",
            "crates",
            "src",
        }:
            return True
        ext = Path(norm).suffix.lower()
        return ext in _KNOWN_FILE_EXTS or norm.endswith("/**")
    ext = Path(stripped).suffix.lower()
    return ext in _KNOWN_FILE_EXTS


def _extract_files_from_body(body: str) -> tuple[str, ...]:
    if not body:
        return ()
    candidates: list[str] = []
    for match in _BACKTICK_RE.finditer(body):
        token = match.group(1).strip().strip(".,;:()\"'<>")
        if _looks_like_repo_file(token):
            candidates.append(token)
    for match in _REPO_PREFIX_RE.finditer(body):
        token = match.group(1).strip().strip(".,;:()\"'<>`")
        if _looks_like_repo_file(token):
            candidates.append(token)
    return _dedupe_normalized_files(candidates, strict=False)


def _parse_labels(raw_labels: Any) -> tuple[str, str, tuple[str, ...]]:
    """Extract ``(role, priority, tags)`` from GitHub or dict label entries."""
    role = ""
    priority = ""
    tags: list[str] = []
    seen_tags: set[str] = set()
    if not isinstance(raw_labels, (list, tuple)):
        return role, priority, ()
    for item in raw_labels:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if not name:
            continue
        role_m = _ROLE_PREFIX_RE.match(name)
        if role_m and not role:
            role = role_m.group(1).strip().lower()
        prio_m = _PRIORITY_RE.match(name)
        if prio_m and not priority:
            priority = prio_m.group(1).upper()
        if name not in seen_tags:
            seen_tags.add(name)
            tags.append(name)
    return role, priority, tuple(tags)


def _coerce_optional_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip().lstrip("#")
    if s.isdigit():
        return int(s)
    return None


def parse_candidate_tasks(payload: Any) -> list[CandidateTask]:
    """Parse task dicts, ``{"tasks": [...]}``, or ``gh issue list`` JSON arrays."""
    if isinstance(payload, dict):
        if isinstance(payload.get("tasks"), list):
            raw_items: Sequence[Any] = payload["tasks"]
        elif any(k in payload for k in ("task_id", "id", "slot", "number", "files", "owned_globs")):
            raw_items = [payload]
        else:
            raise ValueError("Task payload dict must contain a 'tasks' list")
    elif isinstance(payload, (list, tuple)):
        raw_items = payload
    else:
        raise ValueError(f"Unsupported task payload type: {type(payload).__name__}")

    tasks: list[CandidateTask] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, CandidateTask):
            norm_files = _dedupe_normalized_files(item.files, strict=True)
            tasks.append(
                CandidateTask(
                    task_id=item.task_id,
                    title=item.title,
                    files=norm_files,
                    issue_number=item.issue_number,
                    epic_number=item.epic_number,
                    role=item.role,
                    priority=item.priority,
                    tags=item.tags,
                    brief_file=item.brief_file,
                    metadata=dict(item.metadata),
                )
            )
            continue
        if not isinstance(item, Mapping):
            raise ValueError(f"Task entry at index {idx} must be a mapping or CandidateTask")

        issue_num = _coerce_optional_int(
            item.get("issue_number") if item.get("issue_number") is not None else item.get("number", item.get("issue"))
        )
        epic_num = _coerce_optional_int(
            item.get("epic_number") if item.get("epic_number") is not None else item.get("epic")
        )
        raw_id = item.get("task_id") or item.get("id") or item.get("slot")
        if raw_id:
            task_id = str(raw_id).strip()
        elif issue_num is not None:
            task_id = f"issue-{issue_num}"
        else:
            task_id = f"task-{idx}"

        title = str(item.get("title") or item.get("name") or task_id).strip()
        explicit_files = item.get("files")
        if explicit_files is None:
            explicit_files = item.get("owned_globs")
        if explicit_files is None:
            explicit_files = item.get("paths")

        if isinstance(explicit_files, str):
            norm_files = _dedupe_normalized_files([explicit_files], strict=True)
        elif isinstance(explicit_files, (list, tuple)):
            norm_files = _dedupe_normalized_files(explicit_files, strict=True)
        else:
            norm_files = ()

        if not norm_files and isinstance(item.get("body"), str):
            norm_files = _extract_files_from_body(item["body"])

        label_role, label_priority, label_tags = _parse_labels(item.get("labels"))
        raw_role = str(item.get("role") or "").strip()
        role = raw_role or label_role or "builder"

        raw_priority = str(item.get("priority") or "").strip().upper()
        priority = raw_priority or label_priority or "P1"

        raw_tags = item.get("tags")
        merged_tags: list[str] = []
        seen_tags: set[str] = set()
        if isinstance(raw_tags, (list, tuple)):
            for t in raw_tags:
                ts = str(t).strip()
                if ts and ts not in seen_tags:
                    seen_tags.add(ts)
                    merged_tags.append(ts)
        for t in label_tags:
            if t not in seen_tags:
                seen_tags.add(t)
                merged_tags.append(t)

        brief_file = str(item.get("brief_file") or "").strip()
        raw_meta = item.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

        tasks.append(
            CandidateTask(
                task_id=task_id,
                title=title,
                files=norm_files,
                issue_number=issue_num,
                epic_number=epic_num,
                role=role,
                priority=priority,
                tags=tuple(merged_tags),
                brief_file=brief_file,
                metadata=metadata,
            )
        )
    return tasks


# ---------------------------------------------------------------------------
# Signal 2: Git Co-Change Mining (Single Bounded Pass)
# ---------------------------------------------------------------------------


def mine_git_cochange(
    repo_root: Path,
    *,
    max_commits: int = 200,
    max_files_per_commit: int = 25,
    min_cochange_count: int = 2,
) -> dict[str, Any]:
    """Mine historical file co-change scores from a single bounded ``git log`` pass."""
    root = Path(repo_root).resolve()
    empty_fallback = {
        "cochange_mode": "ast_only_fallback",
        "commits_analyzed": 0,
        "file_counts": {},
        "pair_scores": {},
        "pair_counts": {},
    }
    if not root.is_dir() or max_commits <= 0:
        return empty_fallback

    cmd = [
        "git",
        "-C",
        str(root),
        "log",
        "--no-renames",
        "-n",
        str(max_commits),
        "--name-only",
        "--pretty=format:---COMMIT---",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return empty_fallback

    if proc.returncode != 0 or not proc.stdout.strip():
        return empty_fallback

    file_counts: dict[str, int] = {}
    pair_counts: dict[tuple[str, str], int] = {}
    commits_analyzed = 0

    for chunk in proc.stdout.split("---COMMIT---"):
        commit_files_set: set[str] = set()
        for raw_line in chunk.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                commit_files_set.add(normalize_repo_glob(line))
            except ValueError:
                continue
        if len(commit_files_set) < 2 or len(commit_files_set) > max_files_per_commit:
            continue
        commits_analyzed += 1
        sorted_files = sorted(commit_files_set)
        for f in sorted_files:
            file_counts[f] = file_counts.get(f, 0) + 1
        for i in range(len(sorted_files)):
            fa = sorted_files[i]
            for j in range(i + 1, len(sorted_files)):
                pair = (fa, sorted_files[j])
                pair_counts[pair] = pair_counts.get(pair, 0) + 1

    if commits_analyzed < min_cochange_count:
        return {
            "cochange_mode": "ast_only_fallback",
            "commits_analyzed": commits_analyzed,
            "file_counts": file_counts,
            "pair_scores": {},
            "pair_counts": pair_counts,
        }

    pair_scores: dict[tuple[str, str], float] = {}
    for pair, c_ab in pair_counts.items():
        if c_ab < min_cochange_count:
            continue
        fa, fb = pair
        c_a = file_counts.get(fa, 0)
        c_b = file_counts.get(fb, 0)
        denom_j = c_a + c_b - c_ab
        if denom_j <= 0 or c_a <= 0 or c_b <= 0:
            continue
        jaccard = c_ab / denom_j
        lift = (c_ab * commits_analyzed) / (c_a * c_b)
        raw_score = 0.6 * jaccard + 0.4 * (1.0 - math.exp(-max(0.0, lift - 1.0) / 3.0))
        clamped = max(0.0, min(1.0, raw_score))
        pair_scores[pair] = round(clamped, 6)

    return {
        "cochange_mode": "git_history",
        "commits_analyzed": commits_analyzed,
        "file_counts": file_counts,
        "pair_scores": pair_scores,
        "pair_counts": pair_counts,
    }


# ---------------------------------------------------------------------------
# Safe Dynamic Module Loading (Zero sys.path mutations, sys.modules guarded)
# ---------------------------------------------------------------------------


def _load_script_module(repo_root: Path, script_rel: str, label: str) -> Any | None:
    """Safely load a sibling script module with ``sys.modules.get`` guard."""
    candidates = [
        Path(repo_root).resolve() / script_rel,
        Path(__file__).resolve().parents[2] / script_rel,
    ]
    target: Path | None = None
    for cand in candidates:
        if cand.is_file():
            target = cand.resolve()
            break
    if target is None:
        return None

    try:
        st = target.stat()
    except OSError:
        return None

    digest = hashlib.sha256(str(target).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_fractalpus_wp_{label}_{digest}"

    cached = _MODULE_CACHE.get(mod_name)
    if cached is not None:
        cached_mtime, cached_size, cached_mod = cached
        if cached_mtime == st.st_mtime_ns and cached_size == st.st_size and sys.modules.get(mod_name) is cached_mod:
            return cached_mod

    existing = sys.modules.get(mod_name)
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == target:
                _MODULE_CACHE[mod_name] = (st.st_mtime_ns, st.st_size, existing)
                return existing
        except OSError:
            pass

    spec = importlib.util.spec_from_file_location(mod_name, target)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        _MODULE_CACHE.pop(mod_name, None)
        return None
    _MODULE_CACHE[mod_name] = (st.st_mtime_ns, st.st_size, mod)
    return mod


# ---------------------------------------------------------------------------
# Signal 3: AST / Symbol Coupling (Warm SQLite RO or Fast Cold Scoped AST)
# ---------------------------------------------------------------------------


def _resolve_module_to_rel_path(repo_root: Path, mod_name: str, current_rel: str, level: int) -> str | None:
    """Resolve an AST import target to a repo-relative ``.py`` path if it exists."""
    if level > 0:
        base_parts = Path(current_rel).parts[:-1]
        if level - 1 > len(base_parts):
            return None
        anchor = Path(*base_parts[: len(base_parts) - (level - 1)]) if len(base_parts) - (level - 1) > 0 else Path()
        rel_parts = mod_name.split(".") if mod_name else []
        cand_base = anchor.joinpath(*rel_parts)
    else:
        if not mod_name:
            return None
        cand_base = Path(*mod_name.split("."))

    for suffix in (cand_base.with_suffix(".py"), cand_base / "__init__.py"):
        if (repo_root / suffix).is_file():
            return suffix.as_posix()
    # Common scripts/ layout fallback for bare imports (e.g. `import ci_router`)
    if level == 0 and "/" not in cand_base.as_posix():
        scripts_cand = Path("scripts") / cand_base.with_suffix(".py")
        if (repo_root / scripts_cand).is_file():
            return scripts_cand.as_posix()
    return None


def _parse_local_imports(repo_root: Path, rel_path: str) -> set[str]:
    """Parse a single Python file and return its direct local repo-relative imports."""
    full_path = repo_root / rel_path
    if not full_path.is_file():
        return set()
    try:
        source = full_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, SyntaxError, ValueError):
        return set()

    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved = _resolve_module_to_rel_path(repo_root, alias.name, rel_path, 0)
                if resolved and resolved != rel_path:
                    imports.add(resolved)
        elif isinstance(node, ast.ImportFrom):
            base_resolved = _resolve_module_to_rel_path(repo_root, node.module or "", rel_path, node.level or 0)
            if base_resolved and base_resolved != rel_path:
                imports.add(base_resolved)
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub_mod = f"{node.module}.{alias.name}" if node.module else alias.name
                sub_resolved = _resolve_module_to_rel_path(repo_root, sub_mod, rel_path, node.level or 0)
                if sub_resolved and sub_resolved != rel_path:
                    imports.add(sub_resolved)
    return imports


def _is_test_file_path(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    if not name.endswith(".py"):
        return False
    return (
        rel_path.startswith("tests/")
        and (name.startswith("test_") or name.endswith("_test.py"))
    ) or name.startswith("test_") or name.endswith("_test.py")


def _find_impacted_tests_cold(repo_root: Path, candidate_files: Sequence[str]) -> tuple[dict[str, set[str]], int]:
    """Fast substring-prefiltered scan under ``tests/`` for candidate module stems."""
    tests_dir = repo_root / "tests"
    impacted: dict[str, set[str]] = {f: set() for f in candidate_files}
    if not tests_dir.is_dir():
        return impacted, 0

    stem_to_files: dict[str, list[str]] = {}
    for f in candidate_files:
        if not f.endswith(".py"):
            continue
        if _is_test_file_path(f):
            impacted.setdefault(f, set()).add(f)
            continue
        stem = Path(f).stem
        if stem == "__init__":
            parent = Path(f).parent.name
            if len(parent) >= 3:
                stem = parent
        if len(stem) >= 3:
            stem_to_files.setdefault(stem, []).append(f)

    if not stem_to_files:
        return impacted, 0

    stem_bytes = tuple((stem.encode("utf-8"), stem_to_files[stem]) for stem in stem_to_files)
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(tests_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_WALK_DIRS)
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            scanned += 1
            full_path = os.path.join(dirpath, fname)
            try:
                with open(full_path, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            rel_path: str | None = None
            for sb, src_files in stem_bytes:
                if sb in raw:
                    if rel_path is None:
                        rel_path = Path(full_path).relative_to(repo_root).as_posix()
                    for src_file in src_files:
                        impacted.setdefault(src_file, set()).add(rel_path)
    return impacted, scanned


def _score_task_pairs(
    task_files: dict[str, set[str]],
    direct_adj: dict[str, set[str]],
    imports_by_file: dict[str, set[str]],
    impacted_tests_by_file: dict[str, set[str]],
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], tuple[str, ...]]]:
    """Aggregate pairwise AST coupling weights and shared file evidence."""
    task_ids = sorted(task_files.keys())
    pair_weights: dict[tuple[str, str], float] = {}
    pair_shared: dict[tuple[str, str], tuple[str, ...]] = {}

    for i in range(len(task_ids)):
        ta = task_ids[i]
        files_a = task_files[ta]
        imports_a: set[str] = set()
        tests_a: set[str] = set()
        for fa in files_a:
            imports_a.update(imports_by_file.get(fa, ()))
            tests_a.update(impacted_tests_by_file.get(fa, ()))
        for j in range(i + 1, len(task_ids)):
            tb = task_ids[j]
            files_b = task_files[tb]
            imports_b: set[str] = set()
            tests_b: set[str] = set()
            for fb in files_b:
                imports_b.update(imports_by_file.get(fb, ()))
                tests_b.update(impacted_tests_by_file.get(fb, ()))

            # Direct import/call dependency between task A and task B
            direct_hits: set[str] = set()
            direct_edge_count = 0
            for fa in files_a:
                adj = direct_adj.get(fa, ())
                for fb in files_b:
                    if fb != fa and fb in adj:
                        direct_edge_count += 1
                        direct_hits.add(fa)
                        direct_hits.add(fb)
            for fb in files_b:
                adj = direct_adj.get(fb, ())
                for fa in files_a:
                    if fa != fb and fa in adj:
                        if fa not in direct_hits or fb not in direct_hits:
                            direct_edge_count += 1
                        direct_hits.add(fa)
                        direct_hits.add(fb)

            # Shared internal imports (excluding files directly owned by either task)
            shared_imports = (imports_a & imports_b) - files_a - files_b
            # Shared impacted tests (excluding files directly owned by both)
            shared_tests = (tests_a & tests_b) - files_a - files_b

            raw_weight = (
                0.65 * direct_edge_count
                + 0.25 * len(shared_imports)
                + 0.15 * len(shared_tests)
            )
            clamped = max(0.0, min(1.0, raw_weight))
            shared_all = tuple(sorted(direct_hits | shared_imports | shared_tests))
            if clamped > 0.0 or shared_all:
                key = (ta, tb)
                pair_weights[key] = round(clamped, 6)
                pair_shared[key] = shared_all

    return pair_weights, pair_shared


def _extract_ast_warm_db(
    repo_root: Path,
    db_path: Path,
    candidate_files: set[str],
    task_files: dict[str, set[str]],
) -> dict[str, Any] | None:
    """Query a warm, build-complete ``code_graph.db`` in strictly read-only mode."""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        row = conn.execute("SELECT value FROM graph_meta WHERE key = 'build_complete'").fetchone()
        if row is None or str(row[0]) != "1":
            return None
        node_row = conn.execute("SELECT COUNT(*) FROM files").fetchone()
        repo_graph_nodes = int(node_row[0]) if node_row else 0

        all_py = sorted(f for f in candidate_files if f.endswith(".py"))
        direct_adj: dict[str, set[str]] = {f: set() for f in all_py}
        imports_by_file: dict[str, set[str]] = {f: set() for f in all_py}
        impacted_tests: dict[str, set[str]] = {f: set() for f in all_py}
        seen_in_db: set[str] = set()

        if all_py:
            cand_quals: dict[str, str] = {}
            chunk_size = 200
            for start in range(0, len(all_py), chunk_size):
                batch = all_py[start : start + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                for qid, rel in conn.execute(
                    f"SELECT qual_id, rel_path FROM symbols WHERE rel_path IN ({placeholders})",
                    batch,
                ):
                    rel_s = str(rel)
                    cand_quals[str(qid)] = rel_s
                    seen_in_db.add(rel_s)

            qual_list = list(cand_quals.keys())
            neighbor_quals: set[str] = set()
            raw_edges: list[tuple[str, str, str]] = []
            for start in range(0, len(qual_list), chunk_size):
                batch = qual_list[start : start + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                for fq, tq, kind in conn.execute(
                    f"SELECT from_qual, to_qual, kind FROM edges "
                    f"WHERE resolved = 1 AND to_qual IS NOT NULL AND from_qual IN ({placeholders})",
                    batch,
                ):
                    fq_s, tq_s, k_s = str(fq), str(tq), str(kind)
                    raw_edges.append((fq_s, tq_s, k_s))
                    if tq_s not in cand_quals:
                        neighbor_quals.add(tq_s)
                for fq, tq, kind in conn.execute(
                    f"SELECT from_qual, to_qual, kind FROM edges "
                    f"WHERE resolved = 1 AND to_qual IS NOT NULL AND to_qual IN ({placeholders})",
                    batch,
                ):
                    fq_s, tq_s, k_s = str(fq), str(tq), str(kind)
                    raw_edges.append((fq_s, tq_s, k_s))
                    if fq_s not in cand_quals:
                        neighbor_quals.add(fq_s)

            qual_to_rel = dict(cand_quals)
            neigh_list = sorted(neighbor_quals)
            for start in range(0, len(neigh_list), chunk_size):
                batch = neigh_list[start : start + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                for qid, rel in conn.execute(
                    f"SELECT qual_id, rel_path FROM symbols WHERE qual_id IN ({placeholders})",
                    batch,
                ):
                    qual_to_rel[str(qid)] = str(rel)

            for fq, tq, kind in raw_edges:
                src_rel = qual_to_rel.get(fq)
                dst_rel = qual_to_rel.get(tq)
                if not src_rel or not dst_rel or src_rel == dst_rel:
                    continue
                if src_rel in candidate_files:
                    direct_adj.setdefault(src_rel, set()).add(dst_rel)
                    if kind == "import" or not _is_test_file_path(dst_rel):
                        imports_by_file.setdefault(src_rel, set()).add(dst_rel)
                    if _is_test_file_path(dst_rel):
                        impacted_tests.setdefault(src_rel, set()).add(dst_rel)
                if dst_rel in candidate_files:
                    direct_adj.setdefault(dst_rel, set()).add(src_rel)
                    if _is_test_file_path(src_rel):
                        impacted_tests.setdefault(dst_rel, set()).add(src_rel)

        # Supplement any candidate files missing from DB via lightweight AST parse
        missing_py = [f for f in all_py if f not in seen_in_db and (repo_root / f).is_file()]
        for f in missing_py:
            deps = _parse_local_imports(repo_root, f)
            if deps:
                imports_by_file.setdefault(f, set()).update(deps)
                direct_adj.setdefault(f, set()).update(deps)
                for d in deps:
                    direct_adj.setdefault(d, set()).add(f)

        pair_weights, pair_shared = _score_task_pairs(task_files, direct_adj, imports_by_file, impacted_tests)
        return {
            "repo_graph_nodes": repo_graph_nodes,
            "pair_weights": pair_weights,
            "pair_shared_files": pair_shared,
            "impacted_tests_by_file": {f: tuple(sorted(ts)) for f, ts in impacted_tests.items() if ts},
        }
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def extract_ast_coupling(
    repo_root: Path,
    task_files: dict[str, set[str]],
) -> dict[str, Any]:
    """Compute pairwise AST import/symbol/test coupling across tasks in <500ms."""
    root = Path(repo_root).resolve()
    candidate_files: set[str] = set()
    for files in task_files.values():
        for f in files:
            try:
                candidate_files.add(normalize_repo_glob(f))
            except ValueError:
                continue

    db_path = root / ".ops" / "cache" / "code_graph.db"
    if db_path.is_file():
        warm = _extract_ast_warm_db(root, db_path, candidate_files, task_files)
        if warm is not None:
            return warm

    # Cold path: fast scoped AST parsing + prefiltered tests/ scan (never full repo build)
    all_py = sorted(f for f in candidate_files if f.endswith(".py"))
    direct_adj: dict[str, set[str]] = {f: set() for f in all_py}
    imports_by_file: dict[str, set[str]] = {f: set() for f in all_py}
    known_nodes: set[str] = set(all_py)

    for f in all_py:
        deps = _parse_local_imports(root, f)
        imports_by_file[f] = deps
        known_nodes.update(deps)
        for d in deps:
            direct_adj.setdefault(f, set()).add(d)
            direct_adj.setdefault(d, set()).add(f)

    impacted_tests, scanned_tests = _find_impacted_tests_cold(root, all_py)
    pair_weights, pair_shared = _score_task_pairs(task_files, direct_adj, imports_by_file, impacted_tests)

    return {
        "repo_graph_nodes": max(len(known_nodes), len(known_nodes) + scanned_tests),
        "pair_weights": pair_weights,
        "pair_shared_files": pair_shared,
        "impacted_tests_by_file": {f: tuple(sorted(ts)) for f, ts in impacted_tests.items() if ts},
    }


# ---------------------------------------------------------------------------
# Disjoint Lane Partitioning (Union-Find + Convergence Guard)
# ---------------------------------------------------------------------------


def partition_disjoint_lanes(
    tasks: Sequence[CandidateTask],
    edges: Sequence[CouplingEdge],
    *,
    merge_threshold: float = 0.55,
    max_lanes: int | None = None,
    repo_files: Sequence[str] | None = None,
) -> list[list[CandidateTask]]:
    """Partition tasks into strictly disjoint ownership lanes using Union-Find."""
    n = len(tasks)
    if n == 0:
        return []

    parent = list(range(n))
    rank = [0] * n
    id_to_idx: dict[str, int] = {t.task_id: idx for idx, t in enumerate(tasks)}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> bool:
        ra, rb = find(a), find(b)
        if ra == rb:
            return False
        if rank[ra] < rank[rb]:
            parent[ra] = rb
        elif rank[ra] > rank[rb]:
            parent[rb] = ra
        else:
            parent[rb] = ra
            rank[ra] += 1
        return True

    # 1. Merge hard conflicts and edges meeting merge_threshold
    for edge in edges:
        if edge.hard_conflict or edge.total_weight >= merge_threshold:
            ia = id_to_idx.get(edge.source_task)
            ib = id_to_idx.get(edge.target_task)
            if ia is not None and ib is not None:
                union(ia, ib)

    def _build_components() -> list[list[CandidateTask]]:
        groups: dict[int, list[CandidateTask]] = {}
        for idx, task in enumerate(tasks):
            groups.setdefault(find(idx), []).append(task)
        comps = [sorted(g, key=lambda t: t.task_id) for g in groups.values()]
        comps.sort(key=lambda c: c[0].task_id)
        return comps

    # 2. Enforce max_lanes via greedy max cross-component coupling merge
    if max_lanes is not None and max_lanes >= 1:
        while True:
            comps = _build_components()
            if len(comps) <= max_lanes:
                break
            comp_of_task: dict[str, int] = {}
            for ci, comp in enumerate(comps):
                for t in comp:
                    comp_of_task[t.task_id] = ci
            cross_weights: dict[tuple[int, int], float] = {}
            for edge in edges:
                ca = comp_of_task.get(edge.source_task)
                cb = comp_of_task.get(edge.target_task)
                if ca is None or cb is None or ca == cb:
                    continue
                pair = (ca, cb) if ca < cb else (cb, ca)
                cross_weights[pair] = cross_weights.get(pair, 0.0) + edge.total_weight

            best_pair: tuple[int, int] | None = None
            best_key: tuple[float, str, str] | None = None
            for ci in range(len(comps)):
                for cj in range(ci + 1, len(comps)):
                    w = cross_weights.get((ci, cj), 0.0)
                    cand_key = (-w, comps[ci][0].task_id, comps[cj][0].task_id)
                    if best_key is None or cand_key < best_key:
                        best_key = cand_key
                        best_pair = (ci, cj)
            if best_pair is None:
                break
            ia = id_to_idx[comps[best_pair[0]][0].task_id]
            ib = id_to_idx[comps[best_pair[1]][0].task_id]
            union(ia, ib)

    # 3. Mechanical post-partition convergence loop: guarantee zero glob overlaps
    norm_repo = _normalize_repo_files(repo_files)
    while True:
        comps = _build_components()
        merged_any = False
        for ci in range(len(comps)):
            globs_a = [g for t in comps[ci] for g in t.files]
            if not globs_a:
                continue
            for cj in range(ci + 1, len(comps)):
                globs_b = [g for t in comps[cj] for g in t.files]
                if not globs_b:
                    continue
                hit = False
                for ga in globs_a:
                    for gb in globs_b:
                        if _globs_intersect_norm(ga, gb, norm_repo):
                            hit = True
                            break
                    if hit:
                        break
                if hit:
                    ia = id_to_idx[comps[ci][0].task_id]
                    ib = id_to_idx[comps[cj][0].task_id]
                    if union(ia, ib):
                        merged_any = True
        if not merged_any:
            return comps


# ---------------------------------------------------------------------------
# Topology Routing & CI Path Prediction
# ---------------------------------------------------------------------------


def _expand_lane_files(files: Sequence[str], repo_files: Sequence[str] | None) -> tuple[str, ...]:
    """Expand globs against ``repo_files`` while preserving unmatched patterns."""
    seen: set[str] = set()
    resolved: list[str] = []
    for raw in files:
        norm = normalize_repo_glob(raw)
        if _has_glob_meta(norm) and repo_files:
            matches = _expand_glob_files(norm, repo_files)
            if matches:
                for m in matches:
                    if m not in seen:
                        seen.add(m)
                        resolved.append(m)
                continue
        if norm not in seen:
            seen.add(norm)
            resolved.append(norm)
    return tuple(sorted(resolved))


def classify_lane_topology(
    files: Sequence[str],
    *,
    sniper_max_files: int | None = None,
    repo_files: Sequence[str] | None = None,
) -> tuple[str, str, int]:
    """Classify a lane as ``1-hop_sniper`` or ``strict_4_tier``."""
    eff_sniper_max = (
        _load_canonical_sniper_max_files_default()
        if sniper_max_files is None
        else int(sniper_max_files)
    )
    norm_files = [normalize_repo_glob(f) for f in files if f and f.strip()]
    if not norm_files:
        return ("1-hop_sniper", "Empty scope (0 files)", 0)

    has_broad = any(_is_broad_glob(f) for f in norm_files)
    resolved = _expand_lane_files(norm_files, repo_files)
    file_count = len(resolved)

    subsystems: set[str] = set()
    for f in resolved:
        parts = f.split("/")
        subsystems.add(parts[0] if len(parts) > 1 else "<root>")
    subsystem_count = len(subsystems)

    reasons: list[str] = []
    if has_broad:
        reasons.append("contains broad multi-subsystem glob")
    if file_count > eff_sniper_max:
        reasons.append(f"file_count={file_count} > sniper_max_files={eff_sniper_max}")
    if subsystem_count > 2:
        reasons.append(f"subsystem_count={subsystem_count} > 2")

    if reasons:
        return ("strict_4_tier", "; ".join(reasons), subsystem_count)
    return (
        "1-hop_sniper",
        f"file_count={file_count} <= {eff_sniper_max} and subsystem_count={subsystem_count} <= 2",
        subsystem_count,
    )


def _fallback_is_conftest(posix_path: str) -> bool:
    return posix_path.rsplit("/", 1)[-1] == "conftest.py"


def _fallback_shard_policy(ci_path: str, target_count: int) -> tuple[int, str]:
    if ci_path == "docs_release_fast":
        return 1, "[1]"
    if ci_path == "ast_scoped" and target_count <= 25:
        return 1, "[1]"
    return 4, "[1,2,3,4]"


def predict_lane_ci_path(
    repo_root: Path,
    files: Sequence[str],
    *,
    precomputed_impacted_tests: dict[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Predict CI routing path, shard count, and pytest targets via ``scripts/ci_router.py``."""
    root = Path(repo_root).resolve()
    norm_files = sorted({normalize_repo_glob(f) for f in files if f and f.strip()})
    if not norm_files:
        return {
            "ci_path": "docs_release_fast",
            "reason": "No files in lane scope",
            "shard_count": 1,
            "pytest_targets": (),
        }

    ci_mod = _load_script_module(root, "scripts/ci_router.py", "ci_router")
    if ci_mod is not None:
        repo_config = ci_mod._load_repo_config(root)
        high_risk_globs = ci_mod._load_high_risk_globs(repo_config)
        is_conftest = ci_mod._is_conftest_path
        is_high_risk = lambda p: ci_mod._is_high_risk_path(p, high_risk_globs)
        fast_path_targets = lambda p: ci_mod._fast_path_targets_for_file(p, set())
        route_polyglot = lambda fs: ci_mod._route_polyglot_changes(fs, repo_config)
        shard_policy = ci_mod._shard_policy
    else:
        repo_config = {}
        is_conftest = _fallback_is_conftest
        is_high_risk = lambda p: p.startswith((".github/workflows/", "hooks/", "schemas/"))
        fast_path_targets = lambda p: ("tests/",) if p.startswith(("docs/", "assets/")) else None
        route_polyglot = lambda fs: ([], [], [], {}, any(f.endswith(".py") for f in fs))
        shard_policy = _fallback_shard_policy

    broad_hits = [f for f in norm_files if _is_broad_glob(f)]
    conftest_hits = [f for f in norm_files if is_conftest(f)]
    high_risk_hits = [f for f in norm_files if is_high_risk(f)]

    if broad_hits or conftest_hits or high_risk_hits:
        reasons: list[str] = []
        if high_risk_hits:
            reasons.append(f"high_risk={','.join(high_risk_hits[:3])}")
        if conftest_hits:
            reasons.append(f"conftest={','.join(conftest_hits[:2])}")
        if broad_hits:
            reasons.append(f"broad_glob={','.join(broad_hits[:2])}")
        shard_count, _matrix = shard_policy("full_matrix", 0)
        return {
            "ci_path": "full_matrix",
            "reason": "; ".join(reasons),
            "shard_count": int(shard_count),
            "pytest_targets": (),
        }

    # Check if every file qualifies for docs_release_fast
    fast_targets: set[str] = set()
    all_fast = True
    for f in norm_files:
        targets = fast_path_targets(f)
        if targets is None:
            all_fast = False
            break
        fast_targets.update(targets)

    if all_fast:
        sorted_targets = tuple(sorted(fast_targets))
        shard_count, _matrix = shard_policy("docs_release_fast", len(sorted_targets))
        return {
            "ci_path": "docs_release_fast",
            "reason": f"All {len(norm_files)} file(s) qualify for fast-path tests",
            "shard_count": int(shard_count),
            "pytest_targets": sorted_targets,
        }

    # ast_scoped path
    scoped_targets: set[str] = set()
    for f in norm_files:
        if _is_test_file_path(f):
            scoped_targets.add(f)
        if precomputed_impacted_tests and f in precomputed_impacted_tests:
            scoped_targets.update(precomputed_impacted_tests[f])

    if not scoped_targets and precomputed_impacted_tests is None:
        impacted, _scanned = _find_impacted_tests_cold(root, [f for f in norm_files if f.endswith(".py")])
        for tests in impacted.values():
            scoped_targets.update(tests)

    non_py_ecosystems, _pkgs, _cmds, _eco_checks, has_py = route_polyglot(norm_files)
    sorted_targets = tuple(sorted(scoped_targets))
    shard_count, _matrix = shard_policy("ast_scoped", len(sorted_targets))
    reason_parts = [f"Scoped {len(sorted_targets)} test target(s)"]
    if non_py_ecosystems:
        reason_parts.append(f"polyglot={','.join(non_py_ecosystems)}")
    if has_py and not sorted_targets:
        reason_parts.append("no direct impacted tests found")

    return {
        "ci_path": "ast_scoped",
        "reason": "; ".join(reason_parts),
        "shard_count": int(shard_count),
        "pytest_targets": sorted_targets,
    }


# ---------------------------------------------------------------------------
# org_bus Manifest Builder (Strictly Schema-Validated Keys)
# ---------------------------------------------------------------------------


def _slugify_slot(raw: str, fallback_idx: int) -> str:
    slug = _NON_SLOT_CHARS_RE.sub("_", raw.strip().lower()).strip("_")
    return slug or f"lane_{fallback_idx}"


def build_bus_manifest(
    lanes: Sequence[PlannedLane],
    *,
    epic_issue: str = "",
    parent_cid: str = "",
    output_root: str = ".ops/waves/planned",
    project_id: str = "",
) -> dict[str, Any]:
    """Build an ``org_bus launch``-compatible manifest using strictly allowed keys."""
    clean_out_root = output_root.rstrip("/") or ".ops/waves/planned"
    conversations: list[dict[str, Any]] = []
    lane_meta: dict[str, dict[str, Any]] = {}

    for lane in lanes:
        is_sniper = lane.topology_route == "1-hop_sniper"
        level = "L3" if is_sniper else "L2"
        ticket_issue = f"#{lane.issue_numbers[0]}" if lane.issue_numbers else ""
        conv_entry: dict[str, Any] = {
            "slot": lane.slot,
            "title": lane.title,
            "level": level,
            "role": lane.role,
            "sniper": is_sniper,
            "sniper_files": list(lane.resolved_files) if is_sniper else [],
            "brief_file": lane.brief_file,
            "output_dir": f"{clean_out_root}/{lane.slot}",
            "owned_globs": list(lane.owned_globs),
            "epic_issue": epic_issue,
            "ticket_issue": ticket_issue,
            "parent_conversation_id": parent_cid,
            "tags": [lane.topology_route, lane.predicted_ci_path],
            "notes": f"{lane.topology_reason} | CI: {lane.predicted_ci_path} ({lane.predicted_shards} shard(s))",
        }
        conversations.append(conv_entry)
        lane_meta[lane.slot] = {
            "topology_route": lane.topology_route,
            "topology_reason": lane.topology_reason,
            "predicted_ci_path": lane.predicted_ci_path,
            "predicted_ci_reason": lane.predicted_ci_reason,
            "predicted_shards": lane.predicted_shards,
            "predicted_pytest_targets": list(lane.predicted_pytest_targets),
            "file_count": lane.file_count,
            "subsystem_count": lane.subsystem_count,
            "internal_coupling_weight": lane.internal_coupling_weight,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": f"wave-{len(lanes)}l",
        "project_id": project_id,
        "epic_issue": epic_issue,
        "parent_conversation_id": parent_cid,
        "auto_role_layer": True,
        "metadata": {
            "planner": "fractalpus.frontier.wave_planner",
            "lane_count": len(lanes),
            "lanes": lane_meta,
        },
        "conversations": conversations,
    }


# ---------------------------------------------------------------------------
# Repo Config & File Listing Helpers
# ---------------------------------------------------------------------------


def _resolve_sniper_max_files(repo_root: Path, explicit: int | None) -> int:
    if explicit is not None and explicit >= 1:
        return int(explicit)
    try:
        from scripts import config_loader
    except ImportError:
        from fractalpus._paths import load_plugin_script

        config_loader = load_plugin_script("config_loader")

    def _read_layer_val(path: Path) -> int | None:
        return _extract_sniper_max_files(config_loader._read_json_dict(path))

    # Inspect each layer independently (highest -> lowest) so a lower layer's
    # `topology.sniper_max_files` default never shadows a higher layer's
    # documented `adaptive_topology.sniper_max_files` override.
    explicit_cfg = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_cfg:
        val = _read_layer_val(Path(explicit_cfg))
        if val is not None:
            return val

    repo_candidates: list[Path] = [repo_root]
    detected_repo = config_loader.find_repo_root(repo_root)
    if detected_repo is not None and detected_repo != repo_root:
        repo_candidates.append(detected_repo)
    if (
        detected_repo is not None
        and not os.environ.get("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", "").strip()
    ):
        primary = config_loader.resolve_primary_repo_root(detected_repo)
        if primary is not None and primary not in repo_candidates:
            repo_candidates.append(primary)

    for cur_root in repo_candidates:
        for fname in ("fractalpus.local.json", "fractalpus.json", "ORG_CONFIG.json"):
            val = _read_layer_val(cur_root / ".ops" / fname)
            if val is not None:
                return val

    for ucfg_path in reversed(config_loader._default_user_config_paths()):
        val = _read_layer_val(ucfg_path)
        if val is not None:
            return val

    val = _read_layer_val(repo_root / "fractalpus.config.json")
    if val is not None:
        return val

    return _load_canonical_sniper_max_files_default()


def _collect_repo_files(repo_root: Path) -> list[str]:
    """List repo files quickly via ``git ls-files`` with ``os.walk`` fallback."""
    if not repo_root.is_dir():
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            shell=False,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            files: list[str] = []
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    files.append(normalize_repo_glob(line))
                except ValueError:
                    continue
            return sorted(set(files))
    except (OSError, subprocess.TimeoutExpired):
        pass

    walked: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_WALK_DIRS)
        for fname in sorted(filenames):
            rel = (Path(dirpath) / fname).relative_to(repo_root).as_posix()
            try:
                walked.append(normalize_repo_glob(rel))
            except ValueError:
                continue
    return sorted(set(walked))


def _resolve_task_concrete_files(task: CandidateTask, repo_files: Sequence[str]) -> set[str]:
    resolved: set[str] = set()
    for g in task.files:
        if _has_glob_meta(g):
            matches = _expand_glob_files(g, repo_files)
            if matches:
                resolved.update(matches)
            else:
                resolved.add(g)
        else:
            resolved.add(g)
    return resolved


# ---------------------------------------------------------------------------
# End-to-End Wave Planner Entrypoint
# ---------------------------------------------------------------------------


def plan_wave(
    repo_root: Path | str,
    tasks_or_payload: Any,
    *,
    merge_threshold: float = 0.55,
    sniper_max_files: int | None = None,
    max_commits: int = 200,
    max_lanes: int | None = None,
    epic_issue: str = "",
    parent_cid: str = "",
    output_root: str = ".ops/waves/planned",
) -> WavePlanReportV1:
    """Compute a deterministic, mechanically disjoint wave plan across all signals."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    sniper_cap = _resolve_sniper_max_files(root, sniper_max_files)
    tasks = parse_candidate_tasks(tasks_or_payload)
    repo_files = _collect_repo_files(root)

    # Signal 2: Git co-change mining
    cochange = mine_git_cochange(root, max_commits=max_commits)
    cochange_mode = str(cochange.get("cochange_mode", "ast_only_fallback"))
    commits_analyzed = int(cochange.get("commits_analyzed", 0))
    pair_scores: dict[tuple[str, str], float] = cochange.get("pair_scores", {})

    # Resolve task files once for Signal 3 & pair scoring
    task_file_sets: dict[str, set[str]] = {
        t.task_id: _resolve_task_concrete_files(t, repo_files) for t in tasks
    }

    # Signal 3: AST / symbol coupling
    ast_info = extract_ast_coupling(root, task_file_sets)
    repo_graph_nodes = int(ast_info.get("repo_graph_nodes", 0))
    ast_pair_weights: dict[tuple[str, str], float] = ast_info.get("pair_weights", {})
    ast_pair_shared: dict[tuple[str, str], tuple[str, ...]] = ast_info.get("pair_shared_files", {})
    impacted_tests_by_file: dict[str, tuple[str, ...]] = ast_info.get("impacted_tests_by_file", {})

    # Signal 1 + fusion: Build pairwise CouplingEdges
    sorted_tasks = sorted(tasks, key=lambda t: t.task_id)
    coupling_edges: list[CouplingEdge] = []
    for i in range(len(sorted_tasks)):
        ta = sorted_tasks[i]
        files_a = task_file_sets[ta.task_id]
        for j in range(i + 1, len(sorted_tasks)):
            tb = sorted_tasks[j]
            files_b = task_file_sets[tb.task_id]

            # Direct overlap check across declared globs
            overlap_items: set[str] = set()
            for ga in ta.files:
                for gb in tb.files:
                    if _globs_intersect_norm(ga, gb, repo_files):
                        if _has_glob_meta(ga) or _has_glob_meta(gb):
                            exp_a = set(_expand_glob_files(ga, repo_files)) if _has_glob_meta(ga) else {ga}
                            exp_b = set(_expand_glob_files(gb, repo_files)) if _has_glob_meta(gb) else {gb}
                            common = exp_a & exp_b
                            if common:
                                overlap_items.update(common)
                            else:
                                overlap_items.add(ga)
                                overlap_items.add(gb)
                        else:
                            overlap_items.add(ga)
            hard_conflict = bool(overlap_items)

            # AST signal
            key = (ta.task_id, tb.task_id)
            ast_w = float(ast_pair_weights.get(key, 0.0))
            ast_shared = ast_pair_shared.get(key, ())

            # Co-change signal (noisy-OR over cross-task file pairs)
            cc_hits: list[tuple[str, str, float]] = []
            for fa in sorted(files_a):
                for fb in sorted(files_b):
                    if fa == fb:
                        continue
                    pk = (fa, fb) if fa < fb else (fb, fa)
                    sc = pair_scores.get(pk)
                    if sc is not None and sc > 0.0:
                        cc_hits.append((pk[0], pk[1], round(float(sc), 6)))
            cc_hits.sort(key=lambda item: (-item[2], item[0], item[1]))
            if cc_hits:
                surv = 1.0
                for _fa, _fb, sc in cc_hits:
                    surv *= max(0.0, 1.0 - sc)
                cc_w = max(0.0, min(1.0, 1.0 - surv))
            else:
                cc_w = 0.0

            total_w = 1.0 if hard_conflict else max(0.0, min(1.0, 0.55 * ast_w + 0.45 * cc_w))
            if hard_conflict or total_w > 0.0:
                coupling_edges.append(
                    CouplingEdge(
                        source_task=ta.task_id,
                        target_task=tb.task_id,
                        total_weight=round(total_w, 6),
                        hard_conflict=hard_conflict,
                        direct_overlap_files=tuple(sorted(overlap_items)),
                        ast_weight=round(ast_w, 6),
                        ast_shared_files=ast_shared,
                        cochange_weight=round(cc_w, 6),
                        cochange_pairs=tuple(cc_hits),
                    )
                )

    # Partition into strictly disjoint lanes
    components = partition_disjoint_lanes(
        sorted_tasks,
        coupling_edges,
        merge_threshold=merge_threshold,
        max_lanes=max_lanes,
        repo_files=repo_files,
    )

    # Mechanically verify zero cross-lane glob overlaps
    glob_overlap_count = 0
    for ci in range(len(components)):
        globs_a = [g for t in components[ci] for g in t.files]
        for cj in range(ci + 1, len(components)):
            globs_b = [g for t in components[cj] for g in t.files]
            for ga in globs_a:
                for gb in globs_b:
                    if _globs_intersect_norm(ga, gb, repo_files):
                        glob_overlap_count += 1

    # Build PlannedLane records
    used_slots: set[str] = set()
    lanes: list[PlannedLane] = []
    task_to_lane: dict[str, int] = {}
    for lane_idx, comp in enumerate(components, start=1):
        task_ids = tuple(t.task_id for t in comp)
        for tid in task_ids:
            task_to_lane[tid] = lane_idx - 1

        issue_nums = tuple(sorted({t.issue_number for t in comp if t.issue_number is not None}))
        owned_globs = tuple(sorted({g for t in comp for g in t.files}))
        resolved_files = _expand_lane_files(owned_globs, repo_files)

        topology_route, topology_reason, subsystem_count = classify_lane_topology(
            owned_globs,
            sniper_max_files=sniper_cap,
            repo_files=repo_files,
        )
        ci_pred = predict_lane_ci_path(
            root,
            resolved_files or owned_globs,
            precomputed_impacted_tests=impacted_tests_by_file,
        )

        # Internal coupling sum inside this lane
        comp_id_set = set(task_ids)
        internal_w = sum(
            e.total_weight
            for e in coupling_edges
            if e.source_task in comp_id_set and e.target_task in comp_id_set
        )

        base_slug = _slugify_slot(comp[0].task_id if len(comp) == 1 else f"lane_{lane_idx}_{comp[0].task_id}", lane_idx)
        slot = base_slug
        if slot in used_slots:
            suffix = 2
            while f"{base_slug}_{suffix}" in used_slots:
                suffix += 1
            slot = f"{base_slug}_{suffix}"
        used_slots.add(slot)

        title = comp[0].title if len(comp) == 1 else f"Merged lane ({len(comp)} tasks): {comp[0].title}"
        role = comp[0].role
        brief_file = comp[0].brief_file

        lanes.append(
            PlannedLane(
                slot=slot,
                title=title,
                task_ids=task_ids,
                issue_numbers=issue_nums,
                owned_globs=owned_globs,
                resolved_files=resolved_files,
                file_count=len(resolved_files),
                subsystem_count=subsystem_count,
                topology_route=topology_route,
                topology_reason=topology_reason,
                predicted_ci_path=str(ci_pred["ci_path"]),
                predicted_ci_reason=str(ci_pred["reason"]),
                predicted_shards=int(ci_pred["shard_count"]),
                predicted_pytest_targets=tuple(ci_pred["pytest_targets"]),
                internal_coupling_weight=round(internal_w, 6),
                role=role,
                brief_file=brief_file,
            )
        )

    # Build org_bus-compatible manifest
    bus_manifest = build_bus_manifest(
        lanes,
        epic_issue=epic_issue,
        parent_cid=parent_cid,
        output_root=output_root,
    )

    # Universal Scalability Law (USL) summary from residual cross-lane coupling
    n_lanes = len(lanes)
    if n_lanes <= 1:
        alpha = 0.0
        beta = 0.0
        predicted_speedup = float(n_lanes)
    else:
        pair_count = n_lanes * (n_lanes - 1) / 2.0
        cross_weights = [
            e.total_weight
            for e in coupling_edges
            if task_to_lane.get(e.source_task) != task_to_lane.get(e.target_task)
        ]
        mean_cross = sum(cross_weights) / pair_count if pair_count > 0 else 0.0
        alpha = max(0.0, min(1.0, round(mean_cross * 0.5, 6)))
        beta = max(0.0, min(1.0, round((mean_cross ** 2) * 0.25, 6)))
        denom = 1.0 + alpha * (n_lanes - 1) + beta * n_lanes * (n_lanes - 1)
        predicted_speedup = round(n_lanes / denom, 4)

    usl_summary: dict[str, Any] = {
        "lane_count": n_lanes,
        "sniper_lanes": sum(1 for ln in lanes if ln.topology_route == "1-hop_sniper"),
        "four_tier_lanes": sum(1 for ln in lanes if ln.topology_route == "strict_4_tier"),
        "alpha": alpha,
        "beta": beta,
        "predicted_speedup": predicted_speedup,
        "effective_parallelism": predicted_speedup,
        "ci_fast_lanes": sum(1 for ln in lanes if ln.predicted_ci_path == "docs_release_fast"),
        "ci_scoped_lanes": sum(1 for ln in lanes if ln.predicted_ci_path == "ast_scoped"),
        "ci_full_matrix_lanes": sum(1 for ln in lanes if ln.predicted_ci_path == "full_matrix"),
    }

    stable_payload = {
        "schema_version": SCHEMA_VERSION,
        "task_count": len(tasks),
        "lane_count": n_lanes,
        "glob_overlap_count": glob_overlap_count,
        "cochange_mode": cochange_mode,
        "coupling_edges": [e.to_dict() for e in coupling_edges],
        "lanes": [ln.to_dict() for ln in lanes],
        "usl_summary": usl_summary,
    }
    plan_sha256 = hashlib.sha256(
        json.dumps(stable_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    generated_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return WavePlanReportV1(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        generated_utc=generated_utc,
        elapsed_ms=elapsed_ms,
        task_count=len(tasks),
        lane_count=n_lanes,
        glob_overlap_count=glob_overlap_count,
        cochange_commits_analyzed=commits_analyzed,
        cochange_mode=cochange_mode,
        repo_graph_nodes=repo_graph_nodes,
        coupling_edges=tuple(coupling_edges),
        lanes=tuple(lanes),
        bus_manifest=bus_manifest,
        usl_summary=usl_summary,
        plan_sha256=plan_sha256,
    )


def plan_pareto_evolution_wave(
    repo_root: Path | str,
    work_dir: Path | str,
    *,
    generations: int = 1,
    alpha: float = 0.05,
    live_jev: bool = False,
    dry_run: bool = True,
    artifact_kind: str = "prompt_cell",
    target_path: str = "pcp/roles/builder.md",
) -> dict[str, Any]:
    """Harvest execution traces and run a GEPA Pareto evolution wave."""
    from fractalpus.arena.gepa_evolve_loop import GepaEvolveConfig, run_gepa_evolve_loop
    from fractalpus.rsi.pareto_evolver import (
        harvest_execution_traces,
        propose_reflective_mutation,
    )

    bundle = harvest_execution_traces(repo_root)
    config = GepaEvolveConfig(
        work_dir=work_dir,
        repo_root=repo_root,
        generations=generations,
        alpha=alpha,
        live_jev=live_jev,
        dry_run=dry_run,
        artifact_kind=artifact_kind,
        target_path=target_path,
    )
    report = run_gepa_evolve_loop(config)
    return {
        "trace_count": bundle.trace_count,
        "summary": bundle.summary,
        "evolve_report": report.to_dict(),
    }
