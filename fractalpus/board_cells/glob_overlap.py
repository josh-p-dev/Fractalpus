"""Owned-glob normalization and conservative overlap detection for gh_board."""
from __future__ import annotations

import fnmatch
from functools import lru_cache
import re
from typing import Any


def normalize_owned_glob(pattern: str) -> str:
    """Convert backslashes to '/', strip leading './', collapse duplicate '/', reject absolute paths & '..'."""
    if not isinstance(pattern, str):
        raise ValueError(f"owned_glob must be a string, got {type(pattern).__name__}.")
    raw = pattern.strip()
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
    if pre_a and pre_b and not (pre_a.startswith(pre_b) or pre_b.startswith(pre_a)):
        return False
    return True


def _strict_glob_segments_overlap(sa: tuple[str, ...], sb: tuple[str, ...]) -> bool:
    la, lb = len(sa), len(sb)

    @lru_cache(maxsize=None)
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
            if sb[k - 1] != "**" and _segments_may_overlap(sa[-1], sb[k - 1]):
                if _strict_glob_segments_overlap(sa, sb[:k]):
                    return True
    if sb[-1] != "**":
        for k in range(1, len(sa)):
            if sa[k - 1] != "**" and _segments_may_overlap(sb[-1], sa[k - 1]):
                if _strict_glob_segments_overlap(sb, sa[:k]):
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
