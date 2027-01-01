"""Sub-10ms speculative wave-plan conflict-cone preflight for concurrent bus launches.

Pure Python 3.10+ stdlib only, zero import-time side effects.
Uses exact-path and directory-prefix wildcard bucket indexing instead of naive
O(N^2) pairwise fnmatch across all lanes so 200+ disjoint lanes complete well
under the 10ms budget.
"""
from __future__ import annotations

import fnmatch
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_WILDCARD_CHARS = frozenset("*?[")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:/|$)")


def _has_wildcard(segment: str) -> bool:
    return any(ch in _WILDCARD_CHARS for ch in segment)


def normalize_cone_glob(raw_glob: str) -> str:
    """Normalize a repo-relative POSIX cone glob, rejecting unsafe forms."""
    if not isinstance(raw_glob, str):
        raise TypeError(f"Expected string glob, got {type(raw_glob).__name__}")
    cleaned = raw_glob.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("Cone glob must not be empty")
    if cleaned.startswith("/") or _WIN_DRIVE_RE.match(cleaned):
        raise ValueError(f"Cone glob must be repo-relative, not absolute: {raw_glob!r}")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = re.sub(r"/+", "/", cleaned).rstrip("/")
    if not cleaned:
        raise ValueError(f"Cone glob resolves to empty path: {raw_glob!r}")
    parts = cleaned.split("/")
    if ".." in parts:
        raise ValueError(f"Cone glob must not contain parent traversal '..': {raw_glob!r}")
    return cleaned


def _prefix_dir(glob_str: str) -> str:
    """Return the deepest literal directory prefix before any wildcard segment."""
    parts = glob_str.split("/")
    prefix: list[str] = []
    for seg in parts:
        if _has_wildcard(seg):
            break
        prefix.append(seg)
    if len(prefix) == len(parts):
        # Exact file path: parent directory is all but last segment.
        return "/".join(prefix[:-1])
    return "/".join(prefix)


def _ancestor_dirs(dir_path: str) -> list[str]:
    """Return dir_path and all ancestor directories up to root ''."""
    if not dir_path:
        return [""]
    parts = dir_path.split("/")
    ancestors = [""]
    acc: list[str] = []
    for part in parts:
        acc.append(part)
        ancestors.append("/".join(acc))
    return ancestors


def _literal_prefix_and_suffix(seg: str) -> tuple[str, str]:
    """Extract leading and trailing literal characters around the first/last wildcard."""
    first = len(seg)
    last = -1
    for idx, ch in enumerate(seg):
        if ch in _WILDCARD_CHARS:
            first = min(first, idx)
            last = idx
    if last == -1:
        return seg, seg
    return seg[:first], seg[last + 1 :]


def _segments_may_overlap(a: str, b: str) -> bool:
    """Fast conservative check for whether two single path segments can match the same name."""
    if a == b:
        return True
    a_wc = _has_wildcard(a)
    b_wc = _has_wildcard(b)
    if not a_wc and not b_wc:
        return False
    if a_wc and not b_wc:
        return fnmatch.fnmatchcase(b, a)
    if b_wc and not a_wc:
        return fnmatch.fnmatchcase(a, b)
    # Both contain wildcards: compare literal prefix and suffix compatibility.
    a_pre, a_suf = _literal_prefix_and_suffix(a)
    b_pre, b_suf = _literal_prefix_and_suffix(b)
    if a_pre and b_pre and not (a_pre.startswith(b_pre) or b_pre.startswith(a_pre)):
        return False
    return not (a_suf and b_suf and not (a_suf.endswith(b_suf) or b_suf.endswith(a_suf)))


def _match_segments(pat: list[str], target: list[str]) -> bool:
    """Match normalized pattern segments (with ``**``) against exact target segments."""
    pi = 0
    ti = 0
    star_pi = -1
    star_ti = -1
    plen = len(pat)
    tlen = len(target)
    while ti < tlen:
        if pi < plen and pat[pi] == "**":
            star_pi = pi
            star_ti = ti
            pi += 1
        elif pi < plen and fnmatch.fnmatchcase(target[ti], pat[pi]):
            pi += 1
            ti += 1
        elif star_pi != -1:
            pi = star_pi + 1
            star_ti += 1
            ti = star_ti
        else:
            return False
    while pi < plen and pat[pi] == "**":
        pi += 1
    return pi == plen


def _wildcard_segments_may_overlap(a: list[str], b: list[str]) -> bool:
    """Check whether two normalized segment lists (possibly with ``**``) can overlap."""
    n = min(len(a), len(b))
    for i in range(n):
        sa, sb = a[i], b[i]
        if sa == "**" or sb == "**":
            return True
        if not _segments_may_overlap(sa, sb):
            return False
    if len(a) == len(b):
        return True
    longer = a if len(a) > len(b) else b
    return all(seg == "**" for seg in longer[n:])


def globs_may_overlap(a: str, b: str) -> bool:
    """Return True if normalized cone globs ``a`` and ``b`` can match a common path."""
    na = normalize_cone_glob(a)
    nb = normalize_cone_glob(b)
    if na == nb:
        return True
    a_wc = _has_wildcard(na)
    b_wc = _has_wildcard(nb)
    if not a_wc and not b_wc:
        return False
    pa = na.split("/")
    pb = nb.split("/")
    if a_wc and not b_wc:
        return _match_segments(pa, pb)
    if b_wc and not a_wc:
        return _match_segments(pb, pa)
    if _match_segments(pa, pb) or _match_segments(pb, pa):
        return True
    return _wildcard_segments_may_overlap(pa, pb)


def _is_init_py_glob(glob_str: str) -> bool:
    last = glob_str.rsplit("/", 1)[-1]
    return last == "__init__.py"


def _touches_init_py(glob_a: str, glob_b: str) -> bool:
    """Return True if an overlapping pair contends on an ``__init__.py`` file."""
    return _is_init_py_glob(glob_a) or _is_init_py_glob(glob_b)


def _classify_overlap(glob_a: str, glob_b: str) -> str:
    if glob_a == glob_b:
        return "exact"
    a_wc = _has_wildcard(glob_a)
    b_wc = _has_wildcard(glob_b)
    if a_wc != b_wc:
        return "prefix_or_wildcard"
    return "wildcard"


@dataclass
class WaveConePreflightReceipt:
    """Structured receipt emitted by ``run_wave_cone_preflight``."""

    ok: bool
    lane_count: int
    glob_count: int
    conflict_pairs: list[dict[str, Any]] = field(default_factory=list)
    init_py_contentions: list[dict[str, Any]] = field(default_factory=list)
    elapsed_ms: float = 0.0
    budget_ms: float = 10.0
    within_budget: bool = True
    honesty_level: str = "unit_verified"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "lane_count": self.lane_count,
            "glob_count": self.glob_count,
            "conflict_pairs": list(self.conflict_pairs),
            "init_py_contentions": list(self.init_py_contentions),
            "elapsed_ms": self.elapsed_ms,
            "budget_ms": self.budget_ms,
            "within_budget": self.within_budget,
            "honesty_level": self.honesty_level,
        }


def run_wave_cone_preflight(
    lanes: Sequence[Mapping[str, Any]],
    *,
    allow_overlap: bool = False,
    budget_ms: float = 10.0,
) -> WaveConePreflightReceipt:
    """Run indexed conflict-cone preflight across speculative wave lanes.

    Raises ``ValueError`` if any lane specifies an invalid glob (empty, absolute,
    or containing ``..``). Returns a ``WaveConePreflightReceipt`` with ``ok=False``
    when conflicts exist and ``allow_overlap`` is False.
    """
    t0 = time.perf_counter()

    slot_names: list[str] = []
    exact_map: dict[str, list[tuple[int, str]]] = {}
    wildcard_by_dir: dict[str, list[tuple[int, str, list[str]]]] = {}
    glob_count = 0

    for lane_idx, lane in enumerate(lanes):
        slot = str(lane.get("slot") or f"lane-{lane_idx}")
        slot_names.append(slot)
        raw_globs = lane.get("owned_globs") or ()
        for raw in raw_globs:
            norm = normalize_cone_glob(str(raw))
            glob_count += 1
            if _has_wildcard(norm):
                pdir = _prefix_dir(norm)
                wildcard_by_dir.setdefault(pdir, []).append((lane_idx, norm, norm.split("/")))
            else:
                exact_map.setdefault(norm, []).append((lane_idx, norm))

    conflict_pairs: list[dict[str, Any]] = []
    init_py_contentions: list[dict[str, Any]] = []
    seen_pairs: set[tuple[int, int, str, str]] = set()

    def _record(la: int, ga: str, lb: int, gb: str, kind: str) -> None:
        if la == lb:
            return
        if la > lb:
            la, ga, lb, gb = lb, gb, la, ga
        key = (la, lb, ga, gb)
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        entry = {
            "lane_a": slot_names[la],
            "lane_b": slot_names[lb],
            "glob_a": ga,
            "glob_b": gb,
            "kind": kind,
        }
        conflict_pairs.append(entry)
        if _touches_init_py(ga, gb):
            init_py_contentions.append(dict(entry))

    # 1. Exact vs exact (O(G))
    for path, owners in exact_map.items():
        if len(owners) > 1:
            kind = "exact"
            for i in range(len(owners)):
                la, ga = owners[i]
                for j in range(i + 1, len(owners)):
                    lb, gb = owners[j]
                    _record(la, ga, lb, gb, kind)

    # 2. Exact vs wildcard (only inspect wildcards in ancestor directories)
    if wildcard_by_dir:
        for path, owners in exact_map.items():
            parent_dir = path.rsplit("/", 1)[0] if "/" in path else ""
            path_segs = path.split("/")
            for anc in _ancestor_dirs(parent_dir):
                wc_list = wildcard_by_dir.get(anc)
                if not wc_list:
                    continue
                for lw, gw, gw_segs in wc_list:
                    if _match_segments(gw_segs, path_segs):
                        for le, ge in owners:
                            if le != lw:
                                _record(le, ge, lw, gw, _classify_overlap(ge, gw))

        # 3. Wildcard vs wildcard (same dir + ancestor dirs only)
        wc_dirs = list(wildcard_by_dir.keys())
        for d in wc_dirs:
            d_list = wildcard_by_dir[d]
            # Intra-directory pairs
            for i in range(len(d_list)):
                la, ga, pa = d_list[i]
                for j in range(i + 1, len(d_list)):
                    lb, gb, pb = d_list[j]
                    if la != lb and _wildcard_segments_may_overlap(pa, pb):
                        _record(la, ga, lb, gb, _classify_overlap(ga, gb))
            # Cross-directory pairs against strict ancestors
            ancestors = _ancestor_dirs(d)[:-1]
            for anc in ancestors:
                a_list = wildcard_by_dir.get(anc)
                if not a_list:
                    continue
                for la, ga, pa in d_list:
                    for lb, gb, pb in a_list:
                        if la != lb and _wildcard_segments_may_overlap(pa, pb):
                            _record(la, ga, lb, gb, _classify_overlap(ga, gb))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = allow_overlap or not conflict_pairs
    return WaveConePreflightReceipt(
        ok=ok,
        lane_count=len(lanes),
        glob_count=glob_count,
        conflict_pairs=conflict_pairs,
        init_py_contentions=init_py_contentions,
        elapsed_ms=round(elapsed_ms, 4),
        budget_ms=budget_ms,
        within_budget=elapsed_ms <= budget_ms,
        honesty_level="unit_verified",
    )
