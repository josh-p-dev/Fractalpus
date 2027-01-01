"""Pre-flight living-cache freshness and sibling disjoint-glob verifier."""

from __future__ import annotations

import fnmatch
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_MAX_CACHE_AGE_S: float = 300.0
_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        "archived",
        "done",
        "completed",
        "closed",
        "retired",
        "terminal",
        "failed",
        "cancelled",
        "canceled",
    }
)
_WILDCARD_RE = re.compile(r"[*?[\]]")


def _normalize_glob(raw: str) -> str:
    """Normalize a repo-relative path or glob pattern to POSIX form."""
    text = str(raw).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = re.sub(r"/{2,}", "/", text)
    return text


def _has_wildcard(pattern: str) -> bool:
    return bool(_WILDCARD_RE.search(pattern))


def _static_prefix_segments(pattern: str) -> list[str]:
    """Return leading path segments that contain no glob wildcards."""
    parts = [p for p in pattern.split("/") if p]
    prefix: list[str] = []
    for part in parts:
        if _has_wildcard(part):
            break
        prefix.append(part)
    return prefix


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX glob (including ``**``) into a compiled regex."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                out.append(pattern[i : j + 1])
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _segment_match(seg_a: str, seg_b: str) -> bool:
    """Return True if two single path segments can match a common string."""
    if seg_a == seg_b:
        return True
    if not _has_wildcard(seg_a) and not _has_wildcard(seg_b):
        return False
    if fnmatch.fnmatchcase(seg_a, seg_b) or fnmatch.fnmatchcase(seg_b, seg_a):
        return True
    # Check compatible literal prefix/suffix around single-segment wildcards.
    if "*" in seg_a and "*" in seg_b:
        a_pre, a_suf = seg_a.split("*", 1)[0], seg_a.rsplit("*", 1)[-1]
        b_pre, b_suf = seg_b.split("*", 1)[0], seg_b.rsplit("*", 1)[-1]
        pre_ok = a_pre.startswith(b_pre) or b_pre.startswith(a_pre)
        suf_ok = a_suf.endswith(b_suf) or b_suf.endswith(a_suf)
        return pre_ok and suf_ok
    return False


def _globs_overlap(a: str, b: str) -> bool:
    """Return True if two normalized POSIX globs/paths may match the same file."""
    if not a or not b:
        return False
    if a == b:
        return True

    # Handle trailing directory slash as recursive subtree.
    norm_a = f"{a}**" if a.endswith("/") else a
    norm_b = f"{b}**" if b.endswith("/") else b

    # Direct regex and fnmatch checks in both directions.
    if _glob_to_regex(norm_a).match(norm_b) or _glob_to_regex(norm_b).match(norm_a):
        return True
    if fnmatch.fnmatchcase(norm_a, norm_b) or fnmatch.fnmatchcase(norm_b, norm_a):
        return True

    a_wild = _has_wildcard(norm_a)
    b_wild = _has_wildcard(norm_b)
    if not a_wild and not b_wild:
        return False

    parts_a = [p for p in norm_a.split("/") if p]
    parts_b = [p for p in norm_b.split("/") if p]
    has_globstar_a = "**" in parts_a
    has_globstar_b = "**" in parts_b

    # Both patterns share a concrete static prefix; check compatibility.
    pre_a = _static_prefix_segments(norm_a)
    pre_b = _static_prefix_segments(norm_b)
    common_len = min(len(pre_a), len(pre_b))
    if pre_a[:common_len] != pre_b[:common_len]:
        return False

    if has_globstar_a or has_globstar_b:
        return True

    # No globstar: segments must be the same length and pairwise compatible.
    if len(parts_a) != len(parts_b):
        return False
    return all(_segment_match(sa, sb) for sa, sb in zip(parts_a, parts_b, strict=True))


def _resolve_cache_file(cache_path: Path, issue_key: str) -> Path | None:
    """Resolve an issue cache file from either a file path or a cache directory."""
    if cache_path.is_file():
        return cache_path
    if not cache_path.is_dir():
        return None

    exact_names = (
        f"{issue_key}.json",
        f"issue_{issue_key}.json",
        f"issue-{issue_key}.json",
    )
    for name in exact_names:
        candidate = cache_path / name
        if candidate.is_file():
            return candidate

    matches = sorted(
        p for p in cache_path.glob(f"*{issue_key}*.json") if p.is_file()
    )
    return matches[0] if matches else None


def _lane_identifier(lane: Mapping[str, Any]) -> str:
    for key in ("lane_id", "slot", "conversation_id", "id"):
        val = lane.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return "unknown"


def _lane_globs(lane: Mapping[str, Any]) -> list[str]:
    for key in ("owned_globs", "globs", "sniper_files"):
        raw = lane.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            return [_normalize_glob(g) for g in raw if str(g).strip()]
    return []


def check_launch_preflight(
    issue_num: int | str,
    owned_globs: Sequence[str],
    active_lanes: Sequence[Mapping[str, Any]],
    cache_path: str | Path,
    max_age_s: float = DEFAULT_MAX_CACHE_AGE_S,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify living-cache freshness and sibling owned-glob disjointness."""
    issue_key = str(issue_num).strip().lstrip("#")
    eff_cache_path = Path(cache_path)
    eff_max_age = float(max_age_s)
    eff_now = time.time() if now is None else float(now)

    # 1. Living-cache freshness check.
    resolved_file = _resolve_cache_file(eff_cache_path, issue_key)
    cache_age_s: float | None = None
    fresh = False
    cache_reason = "cache_missing"
    reasons: list[str] = []

    if resolved_file is None:
        reasons.append(f"Living cache missing for issue #{issue_key}: {eff_cache_path}")
    else:
        try:
            mtime = resolved_file.stat().st_mtime
        except OSError:
            cache_reason = "cache_unreadable"
            reasons.append(f"Living cache unreadable for issue #{issue_key}: {resolved_file}")
        else:
            cache_age_s = round(max(0.0, eff_now - mtime), 6)
            if cache_age_s > eff_max_age:
                cache_reason = "cache_stale"
                reasons.append(
                    f"Living cache stale for issue #{issue_key}: "
                    f"age={cache_age_s:.2f}s > max_age_s={eff_max_age:.2f}s"
                )
            else:
                fresh = True
                cache_reason = "fresh"

    # 2. Sibling owned-globs disjointness check.
    cand_globs = [_normalize_glob(g) for g in owned_globs if str(g).strip()]
    overlapping_lanes: list[dict[str, Any]] = []
    conflicts: list[str] = []

    if cand_globs:
        for lane in active_lanes:
            status = str(lane.get("status", "")).strip().lower()
            if status in _INACTIVE_STATUSES:
                continue
            other_globs = _lane_globs(lane)
            if not other_globs:
                continue

            cand_hits: set[str] = set()
            active_hits: set[str] = set()
            for cg in cand_globs:
                for ag in other_globs:
                    if _globs_overlap(cg, ag):
                        cand_hits.add(cg)
                        active_hits.add(ag)

            if cand_hits:
                lane_id = _lane_identifier(lane)
                conflicting_globs = sorted(cand_hits | active_hits)
                overlapping_lanes.append(
                    {
                        "lane_id": lane_id,
                        "conflicting_globs": conflicting_globs,
                        "candidate_globs": sorted(cand_hits),
                        "active_globs": sorted(active_hits),
                    }
                )
                msg = (
                    f"Owned glob overlap with active lane '{lane_id}': "
                    f"{', '.join(conflicting_globs)}"
                )
                conflicts.append(msg)
                reasons.append(msg)

    ok = bool(fresh and not overlapping_lanes)
    return {
        "ok": ok,
        "fresh": fresh,
        "overlapping_lanes": overlapping_lanes,
        "conflicts": conflicts,
        "issue_num": issue_key,
        "cache_path": str(eff_cache_path),
        "cache_file": str(resolved_file) if resolved_file is not None else None,
        "cache_age_s": cache_age_s,
        "max_age_s": eff_max_age,
        "cache_reason": cache_reason,
        "reasons": reasons,
    }
