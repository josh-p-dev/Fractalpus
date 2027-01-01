"""Cross-repo duplicate-issue and owned-path scope-collision detector (FS-1 #9010)."""
from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_PRIORITY_TOKEN_RE = re.compile(r"\bp[0-4]\b", re.IGNORECASE)
_ISSUE_REF_RE = re.compile(r"#\d+\b")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_GLOB_META_RE = re.compile(r"[*?\[\]]")
_LEADING_PREFIX_RE = re.compile(r"^(?:new[-_\s]*module|create|add|modify|edit|update)\s*:\s*", re.IGNORECASE)

_STOP_WORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "into", "is", "it", "of", "on", "or", "the", "to", "via", "with",
})

_CLOSED_STATES: frozenset[str] = frozenset({"closed", "done", "merged", "cancelled", "canceled"})


def normalize_owned_path(raw: str) -> str:
    """Normalize an owned path or glob pattern for cross-platform comparison."""
    path = str(raw or "").strip().strip("`\"'")
    path = _LEADING_PREFIX_RE.sub("", path).strip()
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    while "//" in path:
        path = path.replace("//", "/")
    return path.strip("/")


def _is_glob_pattern(pattern: str) -> bool:
    return bool(_GLOB_META_RE.search(pattern))


def _glob_segments_overlap(seg_a: str, seg_b: str) -> bool:
    """Check whether two single path segments (exact or glob) can match a common name."""
    if seg_a == seg_b:
        return True
    if seg_a in {"*", "**"} or seg_b in {"*", "**"}:
        return True
    if fnmatch.fnmatchcase(seg_a, seg_b) or fnmatch.fnmatchcase(seg_b, seg_a):
        return True
    # Compare static prefixes and suffixes around wildcards for patterns like foo_*.py vs foo_bar*.py
    if _is_glob_pattern(seg_a) and _is_glob_pattern(seg_b):
        pre_a = re.split(r"[*?\[\]]", seg_a, maxsplit=1)[0]
        pre_b = re.split(r"[*?\[\]]", seg_b, maxsplit=1)[0]
        suf_a = re.split(r"[*?\[\]]", seg_a[::-1], maxsplit=1)[0][::-1]
        suf_b = re.split(r"[*?\[\]]", seg_b[::-1], maxsplit=1)[0][::-1]
        prefix_ok = pre_a.startswith(pre_b) or pre_b.startswith(pre_a)
        suffix_ok = suf_a.endswith(suf_b) or suf_b.endswith(suf_a)
        return prefix_ok and suffix_ok
    return False


def _static_dir_prefix(pattern: str) -> str:
    parts = pattern.split("/")
    static: list[str] = []
    for part in parts:
        if _is_glob_pattern(part):
            break
        static.append(part)
    return "/".join(static)


def paths_overlap(path_a: str, path_b: str) -> bool:
    """Return True if two normalized owned paths or globs can match the same file."""
    a = normalize_owned_path(path_a)
    b = normalize_owned_path(path_b)
    if not a or not b:
        return False
    if a == b:
        return True
    glob_a = _is_glob_pattern(a)
    glob_b = _is_glob_pattern(b)
    if not glob_a and not glob_b:
        return False
    if glob_a and not glob_b:
        return fnmatch.fnmatchcase(b, a)
    if glob_b and not glob_a:
        return fnmatch.fnmatchcase(a, b)

    # Both are glob patterns.
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True

    parts_a = a.split("/")
    parts_b = b.split("/")

    # Handle recursive '**' glob patterns conservatively via static prefix compatibility.
    if "**" in parts_a or "**" in parts_b:
        pre_a = _static_dir_prefix(a)
        pre_b = _static_dir_prefix(b)
        if not pre_a or not pre_b:
            return True
        return bool(
            pre_a == pre_b
            or pre_a.startswith(f"{pre_b}/")
            or pre_b.startswith(f"{pre_a}/")
        )

    if len(parts_a) != len(parts_b):
        return False
    return all(_glob_segments_overlap(sa, sb) for sa, sb in zip(parts_a, parts_b))


def tokenize_title(title: str) -> frozenset[str]:
    """Normalize and tokenize an issue title for near-duplicate comparison."""
    cleaned = _BRACKET_TAG_RE.sub(" ", str(title or ""))
    cleaned = _PRIORITY_TOKEN_RE.sub(" ", cleaned)
    cleaned = _ISSUE_REF_RE.sub(" ", cleaned)
    cleaned = cleaned.lower()
    raw_tokens = _NON_ALNUM_RE.split(cleaned)
    tokens = {tok for tok in raw_tokens if len(tok) > 1 and tok not in _STOP_WORDS}
    return frozenset(tokens)


def compute_title_similarity(title_a: str, title_b: str) -> float:
    """Compute Jaccard token similarity (0.0..1.0) between two normalized issue titles."""
    tokens_a = tokenize_title(title_a)
    tokens_b = tokenize_title(title_b)
    if not tokens_a or not tokens_b:
        return 0.0
    union = tokens_a | tokens_b
    if not union:
        return 0.0
    return round(len(tokens_a & tokens_b) / len(union), 4)


@dataclass(frozen=True)
class IssueScopeDescriptor:
    """Normalized representation of an issue's identity and declared file ownership."""

    repo: str
    issue_number: int
    title: str
    owned_paths: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    state: str = "open"
    body: str = ""

    def __post_init__(self) -> None:
        normalized_paths = tuple(
            p for p in (normalize_owned_path(item) for item in self.owned_paths) if p
        )
        object.__setattr__(self, "owned_paths", normalized_paths)
        object.__setattr__(self, "labels", tuple(str(lb).strip() for lb in self.labels if str(lb).strip()))
        object.__setattr__(self, "state", str(self.state or "open").strip().lower())

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> IssueScopeDescriptor:
        """Build an ``IssueScopeDescriptor`` from a mapping (e.g. JSON or GitHub payload)."""
        raw_paths = data.get("owned_paths") or data.get("paths") or ()
        if isinstance(raw_paths, str):
            raw_paths = (raw_paths,)
        raw_labels = data.get("labels") or ()
        labels: list[str] = []
        for lb in raw_labels:
            if isinstance(lb, Mapping):
                name = lb.get("name")
                if name:
                    labels.append(str(name))
            elif lb:
                labels.append(str(lb))
        return cls(
            repo=str(data.get("repo") or "").strip(),
            issue_number=int(data.get("issue_number") if data.get("issue_number") is not None else data.get("number", 0)),
            title=str(data.get("title") or "").strip(),
            owned_paths=tuple(str(p) for p in raw_paths),
            labels=tuple(labels),
            state=str(data.get("state") or "open"),
            body=str(data.get("body") or ""),
        )

    def ref(self) -> str:
        return f"{self.repo}#{self.issue_number}" if self.repo else f"#{self.issue_number}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "issue_number": self.issue_number,
            "title": self.title,
            "owned_paths": list(self.owned_paths),
            "labels": list(self.labels),
            "state": self.state,
        }


@dataclass(frozen=True)
class ScopeCollision:
    """Evidence record describing a duplicate-title or owned-path collision between two issues."""

    issue_a: IssueScopeDescriptor
    issue_b: IssueScopeDescriptor
    collision_types: tuple[str, ...]
    title_similarity: float
    colliding_paths: tuple[str, ...]
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_a": self.issue_a.to_dict(),
            "issue_b": self.issue_b.to_dict(),
            "collision_types": list(self.collision_types),
            "title_similarity": self.title_similarity,
            "colliding_paths": list(self.colliding_paths),
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class ScopeCollisionReport:
    """Aggregated fail-closed report produced by ``detect_duplicate_scopes``."""

    has_collisions: bool
    collisions: tuple[ScopeCollision, ...]
    checked_issues: int
    title_similarity_threshold: float
    evaluated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_collisions": self.has_collisions,
            "collisions": [c.to_dict() for c in self.collisions],
            "checked_issues": self.checked_issues,
            "title_similarity_threshold": self.title_similarity_threshold,
            "evaluated_at": self.evaluated_at,
        }


def _find_colliding_paths(paths_a: Sequence[str], paths_b: Sequence[str]) -> tuple[str, ...]:
    hits: list[str] = []
    seen: set[str] = set()
    for pa in paths_a:
        for pb in paths_b:
            if paths_overlap(pa, pb):
                label = pa if pa == pb else f"{pa} <-> {pb}"
                if label not in seen:
                    seen.add(label)
                    hits.append(label)
    return tuple(hits)


def detect_duplicate_scopes(
    descriptors: Iterable[IssueScopeDescriptor | Mapping[str, Any]],
    *,
    title_similarity_threshold: float = 0.60,
    include_closed: bool = False,
) -> ScopeCollisionReport:
    """Detect near-duplicate titles and overlapping owned paths across issue scopes.

    Evaluates all unordered pairs (both same-repo and cross-repo). Fail-closed:
    ``has_collisions`` is ``True`` whenever any pair meets or exceeds
    ``title_similarity_threshold`` or has any overlapping owned paths.
    """
    normalized: list[IssueScopeDescriptor] = []
    for item in descriptors:
        desc = item if isinstance(item, IssueScopeDescriptor) else IssueScopeDescriptor.from_mapping(item)
        if not include_closed and desc.state in _CLOSED_STATES:
            continue
        normalized.append(desc)

    collisions: list[ScopeCollision] = []
    n = len(normalized)
    for i in range(n):
        issue_a = normalized[i]
        for j in range(i + 1, n):
            issue_b = normalized[j]
            similarity = compute_title_similarity(issue_a.title, issue_b.title)
            colliding = _find_colliding_paths(issue_a.owned_paths, issue_b.owned_paths)

            types: list[str] = []
            parts: list[str] = []
            if similarity >= title_similarity_threshold:
                types.append("near_duplicate_title")
                parts.append(f"title_similarity={similarity:.4f} >= {title_similarity_threshold:.2f}")
            if colliding:
                types.append("owned_path_collision")
                parts.append(f"colliding_paths={', '.join(colliding)}")

            if types:
                evidence = f"{issue_a.ref()} vs {issue_b.ref()}: " + "; ".join(parts)
                collisions.append(
                    ScopeCollision(
                        issue_a=issue_a,
                        issue_b=issue_b,
                        collision_types=tuple(types),
                        title_similarity=similarity,
                        colliding_paths=colliding,
                        evidence=evidence,
                    )
                )

    evaluated_at = datetime.now(timezone.utc).isoformat()
    return ScopeCollisionReport(
        has_collisions=bool(collisions),
        collisions=tuple(collisions),
        checked_issues=n,
        title_similarity_threshold=title_similarity_threshold,
        evaluated_at=evaluated_at,
    )
