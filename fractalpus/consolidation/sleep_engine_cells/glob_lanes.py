"""Glob normalization, overlap detection, and disjoint lane partitioning."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from ._common import (
    _facade,
    _GLOB_META_CHARS,
    _PRIORITY_RANK,
    _normalize_priority,
)

def normalize_glob(pattern: str) -> str:
    """Normalize a path or glob pattern to canonical POSIX form.

    Trailing slashes denote directory subtrees and are normalized to ``<dir>/**``.
    """
    raw = str(pattern or "").strip().replace("\\", "/")
    if not raw:
        return ""
    had_trailing_slash = raw.endswith("/") and raw != "/"
    parts = [seg for seg in raw.split("/") if seg and seg != "."]
    if not parts:
        return ""
    # Collapse consecutive '**' segments.
    collapsed: list[str] = []
    for seg in parts:
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    normalized = "/".join(collapsed)
    if had_trailing_slash and not normalized.endswith("/**") and normalized != "**":
        normalized = f"{normalized}/**"
    return normalized


def _has_glob_meta(segment: str) -> bool:
    return any(ch in _facade("_GLOB_META_CHARS", _GLOB_META_CHARS) for ch in segment)


def _expand_dir_prefix_if_bare(norm_glob: str) -> list[str]:
    """Return segment list, expanding bare directory-like literals with ``**``.

    A path with no wildcards and no dot in its final segment (e.g. ``fractalpus/rsi``)
    is treated conservatively as owning descendants so it conflicts with
    ``fractalpus/rsi/consult.py``, whereas ``fractalpus/a.py`` stays exact so it
    does not conflict with ``fractalpus/a.py.bak``.
    """
    segs = norm_glob.split("/") if norm_glob else []
    if not segs:
        return []
    last = segs[-1]
    if (
        all(not _facade("_has_glob_meta", _has_glob_meta)(s) for s in segs)
        and "." not in last
        and last not in ("Makefile", "Dockerfile", "LICENSE")
    ):
        return segs + ["**"]
    return segs


def _tokenize_segment_glob(pattern: str) -> tuple[tuple[str, Any], ...]:
    """Tokenize one POSIX path segment glob into star/any/lit/class tokens."""
    tokens: list[tuple[str, Any]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if not tokens or tokens[-1][0] != "star":
                tokens.append(("star", None))
            i += 1
        elif ch == "?":
            tokens.append(("any", None))
            i += 1
        elif ch == "[":
            j = i + 1
            negated = False
            if j < n and pattern[j] in ("!", "^"):
                negated = True
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                tokens.append(("lit", ch))
                i += 1
                continue
            spec = pattern[i + 1 + (1 if negated else 0) : j]
            chars: set[str] = set()
            k = 0
            while k < len(spec):
                if k + 2 < len(spec) and spec[k + 1] == "-":
                    start_ord = ord(spec[k])
                    end_ord = ord(spec[k + 2])
                    lo, hi = min(start_ord, end_ord), max(start_ord, end_ord)
                    # Cap extreme ranges to avoid excessive allocation.
                    if hi - lo <= 256:
                        for code in range(lo, hi + 1):
                            chars.add(chr(code))
                    else:
                        chars.add(spec[k])
                        chars.add(spec[k + 2])
                    k += 3
                else:
                    chars.add(spec[k])
                    k += 1
            if negated:
                chars.add("/")
            else:
                chars.discard("/")
            tokens.append(("class", (negated, frozenset(chars))))
            i = j + 1
        else:
            tokens.append(("lit", ch))
            i += 1
    return tuple(tokens)


def _single_char_tokens_overlap(a: tuple[str, Any], b: tuple[str, Any]) -> bool:
    ka, va = a
    kb, vb = b
    if ka == "any":
        if kb == "lit":
            return vb != "/"
        if kb == "class":
            neg, cset = vb
            return True if neg else bool(cset)
        return True
    if kb == "any":
        return _facade("_single_char_tokens_overlap", _single_char_tokens_overlap)(b, a)
    if ka == "lit" and kb == "lit":
        return va == vb and va != "/"
    if ka == "lit" and kb == "class":
        neg, cset = vb
        if va == "/":
            return False
        return (va not in cset) if neg else (va in cset)
    if ka == "class" and kb == "lit":
        return _facade("_single_char_tokens_overlap", _single_char_tokens_overlap)(b, a)
    if ka == "class" and kb == "class":
        neg_a, set_a = va
        neg_b, set_b = vb
        if not neg_a and not neg_b:
            return bool(set_a & set_b)
        if neg_a and neg_b:
            return True
        pos_set = set_b if neg_a else set_a
        excl_set = set_a if neg_a else set_b
        return bool(pos_set - excl_set)
    return True


@lru_cache(maxsize=4096)
def _segment_patterns_overlap(seg_a: str, seg_b: str) -> bool:
    """Return True iff two single-segment glob patterns can match a common name."""
    if seg_a == seg_b:
        return True
    if seg_a == "*" or seg_b == "*":
        return True
    if not _facade("_has_glob_meta", _has_glob_meta)(seg_a) and not _facade("_has_glob_meta", _has_glob_meta)(seg_b):
        return seg_a == seg_b

    toks_a = _facade("_tokenize_segment_glob", _tokenize_segment_glob)(seg_a)
    toks_b = _facade("_tokenize_segment_glob", _tokenize_segment_glob)(seg_b)
    len_a = len(toks_a)
    len_b = len(toks_b)

    @lru_cache(maxsize=None)
    def _dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i == len_a:
            return all(toks_b[k][0] == "star" for k in range(j, len_b))
        if j == len_b:
            return all(toks_a[k][0] == "star" for k in range(i, len_a))
        ta = toks_a[i]
        tb = toks_b[j]
        if ta[0] == "star" and tb[0] == "star":
            return _dp(i + 1, j) or _dp(i, j + 1)
        if ta[0] == "star":
            return _dp(i + 1, j) or _dp(i, j + 1)
        if tb[0] == "star":
            return _dp(i, j + 1) or _dp(i + 1, j)
        if _facade("_single_char_tokens_overlap", _single_char_tokens_overlap)(ta, tb):
            return _dp(i + 1, j + 1)
        return False

    return _dp(0, 0)


def _segment_lists_overlap(segs_a: tuple[str, ...], segs_b: tuple[str, ...]) -> bool:
    """Return True iff two segment-level glob lists (with ``**``) can intersect."""
    len_a = len(segs_a)
    len_b = len(segs_b)

    @lru_cache(maxsize=None)
    def _dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i == len_a:
            return all(segs_b[k] == "**" for k in range(j, len_b))
        if j == len_b:
            return all(segs_a[k] == "**" for k in range(i, len_a))
        sa = segs_a[i]
        sb = segs_b[j]
        if sa == "**" and sb == "**":
            return _dp(i + 1, j) or _dp(i, j + 1)
        if sa == "**":
            return _dp(i + 1, j) or _dp(i, j + 1)
        if sb == "**":
            return _dp(i, j + 1) or _dp(i + 1, j)
        if _facade("_segment_patterns_overlap", _segment_patterns_overlap)(sa, sb):
            return _dp(i + 1, j + 1)
        return False

    return _dp(0, 0)


def globs_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True if two normalized file/glob patterns can match any common path."""
    norm_a = _facade("normalize_glob", normalize_glob)(pattern_a)
    norm_b = _facade("normalize_glob", normalize_glob)(pattern_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if norm_a == "**" or norm_b == "**":
        return True

    segs_a_exact = tuple(norm_a.split("/"))
    segs_b_exact = tuple(norm_b.split("/"))
    if _facade("_segment_lists_overlap", _segment_lists_overlap)(segs_a_exact, segs_b_exact):
        return True

    segs_a_exp = tuple(_facade("_expand_dir_prefix_if_bare", _expand_dir_prefix_if_bare)(norm_a))
    segs_b_exp = tuple(_facade("_expand_dir_prefix_if_bare", _expand_dir_prefix_if_bare)(norm_b))
    if segs_a_exp != segs_a_exact or segs_b_exp != segs_b_exact:
        return _facade("_segment_lists_overlap", _segment_lists_overlap)(segs_a_exp, segs_b_exp)
    return False


def verify_lanes_disjoint(
    lanes: Sequence[Mapping[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Algorithmically verify that no two lanes share overlapping ``owned_globs``."""
    conflicts: list[dict[str, Any]] = []
    normalized_entries: list[tuple[str, list[str]]] = []
    for idx, lane in enumerate(lanes):
        lane_id = str(lane.get("lane_id") or f"lane-{idx}")
        raw_globs = lane.get("owned_globs") or []
        norm_globs = [_facade("normalize_glob", normalize_glob)(str(g)) for g in raw_globs if _facade("normalize_glob", normalize_glob)(str(g))]
        normalized_entries.append((lane_id, norm_globs))

    for i in range(len(normalized_entries)):
        id_a, globs_a = normalized_entries[i]
        for j in range(i + 1, len(normalized_entries)):
            id_b, globs_b = normalized_entries[j]
            for ga in globs_a:
                for gb in globs_b:
                    if _facade("globs_overlap", globs_overlap)(ga, gb):
                        conflicts.append(
                            {
                                "lane_a": id_a,
                                "glob_a": ga,
                                "lane_b": id_b,
                                "glob_b": gb,
                            }
                        )
    return (len(conflicts) == 0, conflicts)


def partition_disjoint_lanes(
    lanes: Sequence[Mapping[str, Any]],
    *,
    max_lanes: int | None = None,
) -> list[dict[str, Any]]:
    """Deterministically deduplicate and partition lanes so owned globs never overlap."""
    ordered = sorted(
        (dict(lane) for lane in lanes),
        key=lambda lane: (
            _facade("_PRIORITY_RANK", _PRIORITY_RANK).get(_facade("_normalize_priority", _normalize_priority)(lane.get("priority")), 99),
            str(lane.get("source_kind") or ""),
            str(lane.get("lane_id") or ""),
        ),
    )

    claimed_globs: list[str] = []
    result: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    for lane in ordered:
        if max_lanes is not None and len(result) >= max(0, int(max_lanes)):
            break
        raw_globs = lane.get("owned_globs") or []
        kept_globs: list[str] = []
        seen_in_lane: set[str] = set()
        for raw_g in raw_globs:
            ng = _facade("normalize_glob", normalize_glob)(str(raw_g))
            if not ng or ng in seen_in_lane:
                continue
            if any(_facade("globs_overlap", globs_overlap)(ng, claimed) for claimed in claimed_globs):
                continue
            if any(_facade("globs_overlap", globs_overlap)(ng, existing) for existing in kept_globs):
                continue
            kept_globs.append(ng)
            seen_in_lane.add(ng)

        if not kept_globs:
            continue

        lane_id = str(lane.get("lane_id") or "lane")
        if lane_id in used_ids:
            suffix = 2
            while f"{lane_id}-{suffix}" in used_ids:
                suffix += 1
            lane_id = f"{lane_id}-{suffix}"
        used_ids.add(lane_id)

        cleaned = dict(lane)
        cleaned["lane_id"] = lane_id
        cleaned["priority"] = _facade("_normalize_priority", _normalize_priority)(lane.get("priority"))
        cleaned["owned_globs"] = sorted(kept_globs)
        result.append(cleaned)
        claimed_globs.extend(kept_globs)

    ok, conflicts = _facade("verify_lanes_disjoint", verify_lanes_disjoint)(result)
    if not ok:
        raise RuntimeError(
            f"partition_disjoint_lanes failed post-condition check: {conflicts}"
        )
    return result
