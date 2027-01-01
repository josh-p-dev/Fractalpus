"""Owned-glob normalization and conservative overlap detection for gh_board."""
from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any


def normalize_owned_glob(pattern: str) -> str:
    """Convert backslashes to '/', strip leading './', collapse duplicate '/', reject absolute paths & '..'."""
    if not isinstance(pattern, str):
        raise ValueError(f"owned_glob must be a string, got {type(pattern).__name__}.")  # noqa: TRY004
    raw = pattern.strip()
    if raw.lower().startswith("new-module:"):
        raw = raw[len("new-module:"):].strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[a-zA-Z]:(/|$)", posix):
        raise ValueError(
            f"owned_glob {pattern!r} must be a repo-relative glob "
            "(e.g. 'scripts/org_bus.py' or 'waves/...'), not an absolute path. "
            "Use output_dir for external artifact paths."
        )
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _is_glob_segment(seg: str) -> bool:
    return any(ch in seg for ch in "*?[]")


def _literal_extension(seg: str) -> str | None:
    dot = seg.rfind(".")
    if dot <= 0:
        return None
    ext = seg[dot + 1:]
    if not ext or _is_glob_segment(ext):
        return None
    return ext


def _literal_prefix(seg: str) -> str:
    for idx, ch in enumerate(seg):
        if ch in "*?[":
            return seg[:idx]
    return seg


def _expand_glob_segment_variants(segs: list[str]) -> list[tuple[str, ...]]:
    """Expand inline `**` segments into (multi-segment split, single-segment collapse) variants."""
    has_inline = any("**" in seg and seg != "**" for seg in segs)
    if not has_inline:
        return [tuple(segs)]

    multi: list[str] = []
    single: list[str] = []
    for seg in segs:
        if "**" in seg and seg != "**":
            parts = re.split(r"\*{2,}", seg)
            for idx, part in enumerate(parts):
                if idx > 0:
                    multi.append("**")
                if part:
                    prefix = "*" if idx > 0 else ""
                    suffix = "*" if idx < len(parts) - 1 else ""
                    multi.append(f"{prefix}{part}{suffix}")
            single.append(re.sub(r"\*{2,}", "*", seg))
        else:
            multi.append(seg)
            single.append(seg)

    multi_t = tuple(multi)
    single_t = tuple(single)
    return [multi_t] if multi_t == single_t else [multi_t, single_t]


def _segments_may_overlap(pa: str, pb: str) -> bool:
    ga, gb = _is_glob_segment(pa), _is_glob_segment(pb)
    if not ga and not gb:
        return pa == pb
    if ga and not gb:
        return fnmatch.fnmatchcase(pb, pa)
    if gb and not ga:
        return fnmatch.fnmatchcase(pa, pb)
    ea, eb = _literal_extension(pa), _literal_extension(pb)
    if ea is not None and eb is not None and ea != eb:
        return False
    pre_a, pre_b = _literal_prefix(pa), _literal_prefix(pb)
    return not (pre_a and pre_b and not (pre_a.startswith(pre_b) or pre_b.startswith(pre_a)))


def _strict_glob_segments_overlap(sa: tuple[str, ...], sb: tuple[str, ...]) -> bool:
    la, lb = len(sa), len(sb)

    @cache
    def _dp(i: int, j: int) -> bool:
        if i == la and j == lb:
            return True
        if i < la and sa[i] == "**":
            return _dp(i + 1, j) or (j < lb and _dp(i, j + 1))
        if j < lb and sb[j] == "**":
            return _dp(i, j + 1) or (i < la and _dp(i + 1, j))
        if i == la or j == lb:
            return False
        if not _segments_may_overlap(sa[i], sb[j]):
            return False
        return _dp(i + 1, j + 1)

    return _dp(0, 0)


def _glob_segment_pair_overlaps(sa: tuple[str, ...], sb: tuple[str, ...]) -> bool:
    if _strict_glob_segments_overlap(sa, sb):
        return True
    # Directory-prefix overlap: allow one pattern to match a strict non-globstar prefix of the other.
    if sa[-1] != "**":
        for k in range(1, len(sb)):
            if (
                sb[k - 1] != "**"
                and _segments_may_overlap(sa[-1], sb[k - 1])
                and _strict_glob_segments_overlap(sa, sb[:k])
            ):
                return True
    if sb[-1] != "**":
        for k in range(1, len(sa)):
            if (
                sa[k - 1] != "**"
                and _segments_may_overlap(sb[-1], sa[k - 1])
                and _strict_glob_segments_overlap(sb, sa[:k])
            ):
                return True
    return False


def globs_may_overlap(pat_a: str, pat_b: str) -> bool:
    """Pure-stdlib conservative case-insensitive POSIX glob overlap detector."""
    a = normalize_owned_glob(pat_a).lower()
    b = normalize_owned_glob(pat_b).lower()
    if a == b:
        return True
    variants_a = _expand_glob_segment_variants(a.split("/"))
    variants_b = _expand_glob_segment_variants(b.split("/"))
    for sa in variants_a:
        for sb in variants_b:
            if _glob_segment_pair_overlaps(sa, sb):
                return True
    return False


def _is_read_only_entry(entry: dict[str, Any]) -> bool:
    """Return True when an epic or sub-issue is explicitly marked read-only."""
    return (
        entry.get("read_only") is True
        or str(entry.get("mode") or "").strip().lower() == "read_only"
    )


def _collect_epic_owned_globs(epic: dict[str, Any]) -> list[str]:
    globs: list[str] = []
    seen: set[str] = set()

    def _add(raw_list: Any) -> None:
        if not isinstance(raw_list, list):
            return
        for item in raw_list:
            if isinstance(item, str) and item.strip():
                norm = normalize_owned_glob(item)
                key = norm.lower()
                if key not in seen:
                    seen.add(key)
                    globs.append(norm)

    _add(epic.get("owned_globs"))
    for sub in epic.get("sub_issues") or []:
        if isinstance(sub, dict) and not _is_read_only_entry(sub):
            _add(sub.get("owned_globs"))
    return globs


def find_epic_glob_overlaps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect overlapping owned_globs across sibling epics (including their sub_issues)."""
    epics_info: list[tuple[str, str, list[str]]] = []
    for ep in plan.get("epics") or []:
        if not isinstance(ep, dict) or _is_read_only_entry(ep):
            continue
        key = str(ep.get("key") or "").strip() or "<unnamed>"
        title = str(ep.get("title") or "").strip()
        globs = _collect_epic_owned_globs(ep)
        if globs:
            epics_info.append((key, title, globs))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(epics_info)):
        key_a, title_a, globs_a = epics_info[i]
        for j in range(i + 1, len(epics_info)):
            key_b, title_b, globs_b = epics_info[j]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb):
                        overlaps.append({
                            "epic_a": key_a,
                            "epic_a_title": title_a,
                            "glob_a": ga,
                            "epic_b": key_b,
                            "epic_b_title": title_b,
                            "glob_b": gb,
                        })
    return overlaps


def _format_epic_glob_overlap_error(overlaps: list[dict[str, Any]]) -> str:
    details = "; ".join(
        f"{ov['epic_a']} ({ov['epic_a_title'] or ov['epic_a']}): {ov['glob_a']}"
        f" <-> {ov['epic_b']} ({ov['epic_b_title'] or ov['epic_b']}): {ov['glob_b']}"
        for ov in overlaps
    )
    return f"Owned glob overlap detected between sibling epics: {details}"


_GLOB_SECTION_HEADER_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|(?:\*\*|__)\s*)?(?:owned[\s_-]*globs|disjoint[\s_-]*files)"
    r"(?:\s*(?:\*\*|__))?\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_MARKDOWN_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_INVALID_PATH_CHARS_RE = re.compile(r'[\s"\'()<>|;&$=`]')


def _looks_like_repo_glob(token: str) -> bool:
    """Return True if token plausibly represents a repo-relative file path or glob."""
    raw = token.strip()
    if not raw or len(raw) > 260:
        return False
    if "://" in raw or raw.startswith(("-", "~", "/", "\\")):
        return False
    if _INVALID_PATH_CHARS_RE.search(raw):
        return False
    posix = raw.replace("\\", "/")
    if "/" in posix:
        return True
    if any(ch in posix for ch in "*?[]"):
        return True
    # Single-segment filename with an extension (e.g., pyproject.toml, README.md).
    dot = posix.rfind(".")
    if 0 < dot < len(posix) - 1:
        ext = posix[dot + 1:]
        if ext.isalnum() and len(ext) <= 10:
            return True
    return False


def _try_normalize_glob(candidate: str) -> str | None:
    cleaned = candidate.strip().strip("`\"'").rstrip(",;:")
    if not _looks_like_repo_glob(cleaned):
        return None
    try:
        return normalize_owned_glob(cleaned)
    except ValueError:
        return None


def _split_inline_glob_candidates(text: str) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    backticked = _BACKTICK_RE.findall(stripped)
    if backticked:
        return backticked
    return [part.strip() for part in stripped.split(",") if part.strip()]


def extract_globs_from_issue_body(body: str) -> list[str]:
    """Extract normalized repo-relative file paths/globs from an open issue/Epic body."""
    if not isinstance(body, str) or not body.strip():
        return []

    globs: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        norm = _try_normalize_glob(candidate)
        if norm is None:
            return
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            globs.append(norm)

    in_glob_section = False
    for line in body.splitlines():
        header_match = _GLOB_SECTION_HEADER_RE.match(line)
        if header_match:
            in_glob_section = True
            remainder = header_match.group(1).strip()
            for cand in _split_inline_glob_candidates(remainder):
                _add(cand)
            continue

        if _MARKDOWN_HEADING_RE.match(line):
            in_glob_section = False

        if in_glob_section:
            stripped = line.strip()
            if not stripped:
                continue
            bullet_match = _BULLET_PREFIX_RE.match(line)
            content = bullet_match.group(1).strip() if bullet_match else stripped
            backticked = _BACKTICK_RE.findall(content)
            if backticked:
                for cand in backticked:
                    _add(cand)
            else:
                # Take comma-separated items or the leading path token before prose.
                if "," in content:
                    for part in content.split(","):
                        _add(part.strip().split()[0] if part.strip() else "")
                else:
                    first_token = content.split()[0] if content.split() else ""
                    _add(first_token)
            continue

        for cand in _BACKTICK_RE.findall(line):
            _add(cand)

    return globs


def _collect_entry_globs(
    entry: Mapping[str, Any],
    *,
    include_body: bool = False,
    skip_invalid: bool = False,
) -> list[str]:
    globs: list[str] = []
    seen: set[str] = set()

    def _add_raw(raw_list: Any) -> None:
        if isinstance(raw_list, str):
            items: Sequence[Any] = [raw_list]
        elif isinstance(raw_list, Sequence):
            items = raw_list
        else:
            return
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            if skip_invalid:
                try:
                    norm = normalize_owned_glob(item)
                except ValueError:
                    continue
            else:
                norm = normalize_owned_glob(item)
            key = norm.lower()
            if key not in seen:
                seen.add(key)
                globs.append(norm)

    _add_raw(entry.get("disjoint_files"))
    _add_raw(entry.get("owned_globs"))

    if include_body:
        body = entry.get("body")
        if isinstance(body, str) and body.strip():
            for norm in extract_globs_from_issue_body(body):
                key = norm.lower()
                if key not in seen:
                    seen.add(key)
                    globs.append(norm)

    return globs


def find_sub_issue_glob_overlaps(
    sub_issues: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Detect pairwise glob overlaps across sibling sub-issues."""
    entries: list[tuple[int, str, list[str]]] = []
    for idx, sub in enumerate(sub_issues):
        if not isinstance(sub, Mapping) or _is_read_only_entry(dict(sub)):
            continue
        title = str(sub.get("title") or "").strip()
        globs = _collect_entry_globs(sub)
        if globs:
            entries.append((idx, title, globs))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(entries)):
        idx_a, title_a, globs_a = entries[i]
        for j in range(i + 1, len(entries)):
            idx_b, title_b, globs_b = entries[j]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb):
                        overlaps.append({
                            "kind": "sibling_overlap",
                            "sub_issue_a_index": idx_a,
                            "sub_issue_a_title": title_a,
                            "glob_a": ga,
                            "sub_issue_b_index": idx_b,
                            "sub_issue_b_title": title_b,
                            "glob_b": gb,
                        })
    return overlaps


def find_open_epic_glob_overlaps(
    sub_issues: Sequence[Mapping[str, Any]],
    open_epics: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Detect pairwise glob overlaps between planned sub-issues and open Epics."""
    sub_entries: list[tuple[int, str, list[str]]] = []
    for idx, sub in enumerate(sub_issues):
        if not isinstance(sub, Mapping) or _is_read_only_entry(dict(sub)):
            continue
        title = str(sub.get("title") or "").strip()
        globs = _collect_entry_globs(sub)
        if globs:
            sub_entries.append((idx, title, globs))

    epic_entries: list[tuple[Any, str, list[str]]] = []
    for epic in open_epics:
        if not isinstance(epic, Mapping) or _is_read_only_entry(dict(epic)):
            continue
        number = epic.get("number")
        title = str(epic.get("title") or "").strip()
        globs = _collect_entry_globs(epic, include_body=True, skip_invalid=True)
        if globs:
            epic_entries.append((number, title, globs))

    overlaps: list[dict[str, Any]] = []
    for idx, sub_title, sub_globs in sub_entries:
        for epic_number, epic_title, epic_globs in epic_entries:
            for ga in sub_globs:
                for gb in epic_globs:
                    if globs_may_overlap(ga, gb):
                        overlaps.append({
                            "kind": "open_epic_overlap",
                            "sub_issue_index": idx,
                            "sub_issue_title": sub_title,
                            "glob_a": ga,
                            "open_epic_number": epic_number,
                            "open_epic_title": epic_title,
                            "glob_b": gb,
                        })
    return overlaps


def verify_plan_glob_disjointness(
    sub_issues: Sequence[Mapping[str, Any]],
    *,
    open_epics: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Verify planned sub-issues are glob-disjoint from each other and from open Epics."""
    sibling_overlaps = find_sub_issue_glob_overlaps(sub_issues)
    open_epic_overlaps = find_open_epic_glob_overlaps(sub_issues, open_epics)
    overlaps = [*sibling_overlaps, *open_epic_overlaps]

    errors: list[str] = []
    for ov in sibling_overlaps:
        a_label = ov["sub_issue_a_title"] or f"sub-issue #{ov['sub_issue_a_index']}"
        b_label = ov["sub_issue_b_title"] or f"sub-issue #{ov['sub_issue_b_index']}"
        errors.append(
            f"Sibling sub-issue glob overlap: [{ov['sub_issue_a_index']}] {a_label} "
            f"({ov['glob_a']!r}) overlaps with [{ov['sub_issue_b_index']}] {b_label} "
            f"({ov['glob_b']!r})."
        )
    for ov in open_epic_overlaps:
        sub_label = ov["sub_issue_title"] or f"sub-issue #{ov['sub_issue_index']}"
        epic_num = ov["open_epic_number"]
        epic_ref = f"#{epic_num}" if epic_num is not None else "<unknown>"
        epic_label = ov["open_epic_title"] or f"open epic {epic_ref}"
        errors.append(
            f"Open epic glob overlap: [{ov['sub_issue_index']}] {sub_label} "
            f"({ov['glob_a']!r}) overlaps with open epic {epic_ref} ({epic_label}) "
            f"({ov['glob_b']!r})."
        )

    is_disjoint = not overlaps
    return {
        "ok": is_disjoint,
        "disjoint": is_disjoint,
        "sibling_overlaps": sibling_overlaps,
        "open_epic_overlaps": open_epic_overlaps,
        "overlaps": overlaps,
        "errors": errors,
    }


def verify_glob_overlap_matrix(
    lanes: Mapping[str, Sequence[str]],
    *,
    check_normalization: bool = True,
) -> dict[str, Any]:
    """Verify glob normalization and pairwise conflict matrix across lanes."""
    from fractalpus.board_cells.glob_overlap_matrix_verifier import (
        verify_owned_glob_matrix,
    )

    return verify_owned_glob_matrix(lanes, check_normalization=check_normalization)
