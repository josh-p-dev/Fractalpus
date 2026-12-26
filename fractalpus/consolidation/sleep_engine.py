"""Wave 6 Sleep Consolidation & Living Brain orchestrator (pure Python 3.10+ stdlib).

Coordinates all four autonomic consolidation subsystems under a single
dry-run-by-default contract and emits a cryptographically hashed receipt plus
an algorithmically disjoint ``next_wave_plan.json``:

1. Graveyard antibody harvesting (``reflex_harvester.harvest_graveyard_antibodies``)
2. Cognitive-trace to SmartScripts compilation (``reflex_harvester.compile_traces_to_smartscripts``)
3. Bounded GEPA specialization overlay evolution (``overlay_evolver.evolve_specialization_overlays``)
4. Shift/watch compaction & read-only cost telemetry (``shift_compactor.run_shift_compaction``)
5. Disjoint Next-Wave Seeder (``generate_next_wave_plan``)
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
import dataclasses
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any

from fractalpus.arena.singularity_arena import (
    EXIT_REGRESSION,
    ReleaseRunReceipt,
    compare_release_receipts,
)
from fractalpus.autophagy.entropy_reaper_bot import run_entropy_reaper_bot
from fractalpus.consolidation.overlay_evolver import (
    OverlayEvolutionReport,
    OverlayProposal,
    evolve_specialization_overlays,
)
from fractalpus.consolidation.reflex_harvester import (
    GraveyardHarvestReport,
    TraceCompilerReport,
    compile_traces_to_smartscripts,
    harvest_graveyard_antibodies,
)
from fractalpus.consolidation.shift_compactor import run_shift_compaction
from fractalpus.economics.pareto_bandit import ArmSpec, ParetoBandit, TradeoffVector
from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon
from fractalpus.immune.immune_loop import run_immune_cycle
from fractalpus.vitals.pareto_radar import compute_pareto_radar

SCHEMA_VERSION = "1.0"
VALID_ARENA_MODES: tuple[str, ...] = ("fast", "full", "skip")

_PRIORITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_CLOSED_STATUSES: frozenset[str] = frozenset(
    {"closed", "resolved", "merged", "done", "retired", "archived", "dismissed"}
)
_INACTIVE_SCAR_STATES: frozenset[str] = frozenset(
    {"expired", "superseded", "retired", "inactive", "archived", "quarantined"}
)
_GLOB_META_CHARS = frozenset("*?[")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_ROLE_ID_RE = re.compile(r"^[a-z0-9_]+$")
_REPO_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\])"
    r"((?:fractalpus|scripts|tests|docs|hooks|pcp|benchmarks|assets)/[A-Za-z0-9_.*?-]+(?:/[A-Za-z0-9_.*?-]+)*)"
)
_FRICTION_KEYWORD_GLOBS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("fractalpus bus", "org_bus"), "scripts/org_bus.py"),
    (("pytest", "unittest"), "tests/**"),
    (("gh ",), "scripts/gh_board.py"),
    (("sleep_consolidation", "consolidation"), "fractalpus/consolidation/**"),
)
_DOMAIN_DEFAULT_GLOBS: dict[int, tuple[str, ...]] = {
    1: ("fractalpus/cli.py", "scripts/fractalpus_cli.py"),
    2: ("scripts/anti_theater_guard.py", "scripts/borax_stub_audit.py", "fractalpus/rsi/**"),
    3: ("fractalpus/arena/**", "fractalpus/smartscripts/**"),
}
_DEFAULT_CORE_ROLES: frozenset[str] = frozenset(
    {
        "architect",
        "builder",
        "chief_of_staff",
        "coordinator",
        "integrator",
        "mutation_verifier",
        "researcher",
        "skeptic",
        "verifier",
    }
)

__all__ = [
    "SCHEMA_VERSION",
    "VALID_ARENA_MODES",
    "normalize_glob",
    "globs_overlap",
    "verify_lanes_disjoint",
    "partition_disjoint_lanes",
    "generate_next_wave_plan",
    "run_sleep_consolidation",
    "main",
]


# ---------------------------------------------------------------------------
# Canonical Serialization, Hashing & Atomic I/O
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write LF-normalized JSON via same-dir temp file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = (json.dumps(dict(payload), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(rendered)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp_name, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_default_shifts_dir(ops_dir: Path) -> Path:
    """Resolve ``paths.shifts_dir`` from ``<ops_dir>/fractalpus.json`` if present."""
    cfg_path = ops_dir / "fractalpus.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            cfg = None
        if isinstance(cfg, dict):
            paths = cfg.get("paths")
            if isinstance(paths, dict):
                configured = paths.get("shifts_dir")
                if isinstance(configured, str) and configured.strip():
                    return Path(configured.strip())
    return ops_dir / "shifts"


def _iter_jsonl_safe(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(parsed, dict):
                    yield parsed
    except OSError:
        return


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _slugify(text: str, max_len: int = 32) -> str:
    slug = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    if not slug:
        return "lane"
    return slug[:max_len].strip("-") or "lane"


def _normalize_priority(raw: Any, default: str = "P2") -> str:
    text = str(raw or "").strip().upper()
    if text in _PRIORITY_RANK:
        return text
    if text in ("CRITICAL", "HIGH", "ERROR"):
        return "P1"
    if text in ("LOW", "INFO"):
        return "P3"
    return default


# ---------------------------------------------------------------------------
# Algorithmic Glob Overlap Detection & Disjoint Lane Partitioning
# ---------------------------------------------------------------------------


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
    return any(ch in _GLOB_META_CHARS for ch in segment)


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
        all(not _has_glob_meta(s) for s in segs)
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
        return _single_char_tokens_overlap(b, a)
    if ka == "lit" and kb == "lit":
        return va == vb and va != "/"
    if ka == "lit" and kb == "class":
        neg, cset = vb
        if va == "/":
            return False
        return (va not in cset) if neg else (va in cset)
    if ka == "class" and kb == "lit":
        return _single_char_tokens_overlap(b, a)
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
    if not _has_glob_meta(seg_a) and not _has_glob_meta(seg_b):
        return seg_a == seg_b

    toks_a = _tokenize_segment_glob(seg_a)
    toks_b = _tokenize_segment_glob(seg_b)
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
        if _single_char_tokens_overlap(ta, tb):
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
        if _segment_patterns_overlap(sa, sb):
            return _dp(i + 1, j + 1)
        return False

    return _dp(0, 0)


def globs_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True if two normalized file/glob patterns can match any common path."""
    norm_a = normalize_glob(pattern_a)
    norm_b = normalize_glob(pattern_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if norm_a == "**" or norm_b == "**":
        return True

    segs_a_exact = tuple(norm_a.split("/"))
    segs_b_exact = tuple(norm_b.split("/"))
    if _segment_lists_overlap(segs_a_exact, segs_b_exact):
        return True

    segs_a_exp = tuple(_expand_dir_prefix_if_bare(norm_a))
    segs_b_exp = tuple(_expand_dir_prefix_if_bare(norm_b))
    if segs_a_exp != segs_a_exact or segs_b_exp != segs_b_exact:
        return _segment_lists_overlap(segs_a_exp, segs_b_exp)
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
        norm_globs = [normalize_glob(str(g)) for g in raw_globs if normalize_glob(str(g))]
        normalized_entries.append((lane_id, norm_globs))

    for i in range(len(normalized_entries)):
        id_a, globs_a = normalized_entries[i]
        for j in range(i + 1, len(normalized_entries)):
            id_b, globs_b = normalized_entries[j]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_overlap(ga, gb):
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
            _PRIORITY_RANK.get(_normalize_priority(lane.get("priority")), 99),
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
            ng = normalize_glob(str(raw_g))
            if not ng or ng in seen_in_lane:
                continue
            if any(globs_overlap(ng, claimed) for claimed in claimed_globs):
                continue
            if any(globs_overlap(ng, existing) for existing in kept_globs):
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
        cleaned["priority"] = _normalize_priority(lane.get("priority"))
        cleaned["owned_globs"] = sorted(kept_globs)
        result.append(cleaned)
        claimed_globs.extend(kept_globs)

    ok, conflicts = verify_lanes_disjoint(result)
    if not ok:
        raise RuntimeError(
            f"partition_disjoint_lanes failed post-condition check: {conflicts}"
        )
    return result


# ---------------------------------------------------------------------------
# Next-Wave Seeder Inputs & Generator
# ---------------------------------------------------------------------------


def _glob_matches_repo(pattern: str, repo_path: Path) -> bool:
    """Return True iff at least one real file or directory in ``repo_path`` matches ``pattern``."""
    norm = normalize_glob(pattern)
    if not norm or not repo_path.is_dir():
        return False
    if norm.startswith("/") or any(seg == ".." for seg in norm.split("/")):
        return False
    if norm == "**":
        try:
            next(repo_path.iterdir())
            return True
        except (StopIteration, OSError):
            return False
    if not _has_glob_meta(norm):
        return (repo_path / norm).exists()
    if norm.endswith("/**") and not _has_glob_meta(norm[:-3]):
        base_dir = repo_path / norm[:-3]
        if not base_dir.is_dir():
            return False
        try:
            next(base_dir.iterdir())
            return True
        except (StopIteration, OSError):
            return False
    try:
        for _ in repo_path.glob(norm):
            return True
    except (OSError, ValueError):
        return False
    return False


def _ground_extracted_paths(
    paths: Sequence[str],
    repo_path: Path | None,
) -> list[str]:
    """Keep extracted repo paths; when ``repo_path`` is set, ground to existing paths or parent dirs."""
    grounded: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        norm = normalize_glob(raw)
        if not norm:
            continue
        if repo_path is None:
            if norm not in seen:
                seen.add(norm)
                grounded.append(norm)
            continue
        if _glob_matches_repo(norm, repo_path):
            if norm not in seen:
                seen.add(norm)
                grounded.append(norm)
            continue
        parts = norm.split("/")
        if len(parts) >= 2 and not _has_glob_meta(norm):
            parent_glob = f"{'/'.join(parts[:-1])}/**"
            if _glob_matches_repo(parent_glob, repo_path) and parent_glob not in seen:
                seen.add(parent_glob)
                grounded.append(parent_glob)
    return grounded


def _extract_repo_paths(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _REPO_PATH_RE.finditer(text.replace("\\", "/")):
        norm = normalize_glob(match.group(1))
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)
    return found


def _collect_arena_gaps(
    ops_path: Path,
    *,
    repo_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect arena trajectory/receipt files under ``ops_dir`` for open failures."""
    candidate_files: list[Path] = []
    arena_dir = ops_path / "arena"
    if arena_dir.is_dir():
        candidate_files.extend(sorted(arena_dir.glob("*.jsonl")))
        candidate_files.extend(sorted(arena_dir.glob("*.json")))
    for extra_name in ("arena_trajectory.jsonl", "singularity_arena_trajectory.jsonl"):
        extra = ops_path / extra_name
        if extra.is_file():
            candidate_files.append(extra)

    gaps: list[dict[str, Any]] = []
    seen_gap_ids: set[str] = set()

    def _add_gap(
        *,
        gap_id: str,
        source_path: str,
        domain: int | None,
        task_id: str,
        reason: str,
        severity: str,
        owned_globs: Sequence[str],
    ) -> None:
        if gap_id in seen_gap_ids:
            return
        seen_gap_ids.add(gap_id)
        norm_globs = [normalize_glob(g) for g in owned_globs if normalize_glob(g)]
        if repo_path is not None:
            norm_globs = _ground_extracted_paths(norm_globs, repo_path)
        if not norm_globs:
            defaults = list(_DOMAIN_DEFAULT_GLOBS.get(domain or 2, ("fractalpus/arena/**",)))
            norm_globs = (
                [g for g in defaults if _glob_matches_repo(g, repo_path)]
                if repo_path is not None
                else defaults
            )
        gaps.append(
            {
                "gap_id": gap_id,
                "source_path": source_path,
                "domain": domain,
                "task_id": task_id,
                "reason": reason[:240],
                "severity": _normalize_priority(severity, default="P1"),
                "owned_globs": sorted(set(norm_globs)),
            }
        )

    for file_path in candidate_files:
        records: list[dict[str, Any]]
        if file_path.suffix == ".jsonl":
            records = list(_iter_jsonl_safe(file_path))
        else:
            parsed = _read_json_safe(file_path)
            records = [parsed] if isinstance(parsed, dict) else []

        for row in records:
            if row.get("regressed") is True:
                crit = row.get("critical_regressions") or []
                if isinstance(crit, list) and crit:
                    for item in crit:
                        reason = str(item)
                        gap_id = f"arena-reg-{_slugify(reason, 24)}"
                        _add_gap(
                            gap_id=gap_id,
                            source_path=str(file_path),
                            domain=None,
                            task_id=str(item),
                            reason=f"Critical arena regression: {reason}",
                            severity="P0",
                            owned_globs=_extract_repo_paths(reason) or ("fractalpus/arena/**",),
                        )
                else:
                    cand_ref = str(row.get("candidate_ref") or row.get("ref") or "candidate")
                    gap_id = f"arena-reg-{_slugify(cand_ref, 24)}"
                    _add_gap(
                        gap_id=gap_id,
                        source_path=str(file_path),
                        domain=None,
                        task_id=cand_ref,
                        reason=f"Arena regression recorded for {cand_ref}",
                        severity="P0",
                        owned_globs=("fractalpus/arena/**",),
                    )

            domains = row.get("domains")
            if isinstance(domains, list):
                for dom_obj in domains:
                    if not isinstance(dom_obj, Mapping):
                        continue
                    dom_num = dom_obj.get("domain")
                    dom_int = dom_num if isinstance(dom_num, int) and not isinstance(dom_num, bool) else None
                    tasks = dom_obj.get("tasks")
                    if isinstance(tasks, list):
                        for task in tasks:
                            if not isinstance(task, Mapping):
                                continue
                            if task.get("passed") is False:
                                task_id = str(task.get("task_id") or f"domain-{dom_int}")
                                err_text = str(task.get("reason") or task.get("error") or task_id)
                                _add_gap(
                                    gap_id=f"arena-gap-{_slugify(task_id, 24)}",
                                    source_path=str(file_path),
                                    domain=dom_int,
                                    task_id=task_id,
                                    reason=f"Arena task failed: {err_text}",
                                    severity="P1",
                                    owned_globs=(
                                        _extract_repo_paths(err_text)
                                        or _DOMAIN_DEFAULT_GLOBS.get(dom_int or 2, ("fractalpus/arena/**",))
                                    ),
                                )
                    elif (
                        isinstance(dom_obj.get("pass_rate"), (int, float))
                        and not isinstance(dom_obj.get("pass_rate"), bool)
                        and float(dom_obj["pass_rate"]) < 1.0
                    ):
                        gap_id = f"arena-domain-{dom_int or 'unknown'}"
                        _add_gap(
                            gap_id=gap_id,
                            source_path=str(file_path),
                            domain=dom_int,
                            task_id=gap_id,
                            reason=f"Domain {dom_int} pass_rate={float(dom_obj['pass_rate']):.3f}<1.0",
                            severity="P1",
                            owned_globs=_DOMAIN_DEFAULT_GLOBS.get(dom_int or 2, ("fractalpus/arena/**",)),
                        )

    gaps.sort(key=lambda g: (_PRIORITY_RANK.get(g["severity"], 99), g["gap_id"]))
    return gaps[:20]


def _infer_friction_globs(
    signature: str,
    skeleton: str,
    fingerprint: str,
    *,
    repo_path: Path | None = None,
) -> list[str]:
    del fingerprint  # Never fabricate non-existent ops/friction/* paths from fingerprints.
    extracted = _extract_repo_paths(f"{signature} {skeleton}")
    grounded = _ground_extracted_paths(extracted, repo_path)
    if grounded:
        return grounded
    combined = f"{signature} {skeleton}".lower()
    for keywords, candidate in _FRICTION_KEYWORD_GLOBS:
        if any(kw in combined for kw in keywords):
            if repo_path is not None and _glob_matches_repo(candidate, repo_path):
                return [candidate]
    return []


def _collect_open_friction_specs(
    ops_path: Path,
    *,
    repo_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect open friction candidates and Friction-to-PR specs from ``ops_dir/runtime``."""
    specs: list[dict[str, Any]] = []
    runtime_dir = ops_path / "runtime"

    # 1. Explicit spec files under .ops/runtime/friction_specs/*.json
    specs_dir = runtime_dir / "friction_specs"
    if specs_dir.is_dir():
        for spec_path in sorted(specs_dir.glob("*.json")):
            data = _read_json_safe(spec_path)
            if not isinstance(data, Mapping):
                continue
            status = str(data.get("status") or "open").strip().lower()
            if status in _CLOSED_STATUSES:
                continue
            spec_id = str(data.get("spec_id") or data.get("id") or spec_path.stem)
            target_files = data.get("target_files") or data.get("owned_globs") or []
            if isinstance(target_files, str):
                target_files = [target_files]
            globs = [normalize_glob(str(p)) for p in target_files if normalize_glob(str(p))]
            if repo_path is not None and globs:
                globs = _ground_extracted_paths(globs, repo_path)
            if not globs:
                extracted = _extract_repo_paths(
                    f"{data.get('title') or ''} {data.get('summary') or ''}"
                )
                globs = _ground_extracted_paths(extracted, repo_path)
            specs.append(
                {
                    "spec_id": spec_id,
                    "fingerprint": str(data.get("fingerprint") or _slugify(spec_id, 16)),
                    "signature": str(data.get("signature") or data.get("title") or spec_id),
                    "command_skeleton": str(data.get("command_skeleton") or "")[:160],
                    "occurrences": int(data.get("occurrences") or 1),
                    "severity": _normalize_priority(data.get("severity") or data.get("priority"), "P1"),
                    "status": status,
                    "target_globs": sorted(set(globs)),
                }
            )

    # 2. Deduplicated candidates from unified friction_candidates.jsonl path
    cand_path = _resolve_friction_candidates_path(ops_path)
    if cand_path.is_file():
        counts: Counter[str] = Counter()
        latest: dict[str, dict[str, Any]] = {}
        for row in _iter_jsonl_safe(cand_path):
            status = str(row.get("status") or "").strip().lower()
            if status in _CLOSED_STATUSES:
                continue
            sig = str(row.get("signature") or row.get("tool_name") or "unknown").strip()
            skel = str(row.get("command_skeleton") or row.get("command") or "").strip()
            fp = str(
                row.get("fingerprint")
                or hashlib.sha256(f"{sig}|{skel}".encode("utf-8")).hexdigest()[:16]
            )
            counts[fp] += 1
            latest[fp] = row

        for fp, count in counts.most_common(20):
            row = latest[fp]
            sig = str(row.get("signature") or row.get("tool_name") or "unknown").strip()
            skel = str(row.get("command_skeleton") or row.get("command") or "").strip()
            sev = "P1" if count >= 3 else "P2"
            globs = _infer_friction_globs(sig, skel, fp, repo_path=repo_path)
            specs.append(
                {
                    "spec_id": f"friction-{_slugify(fp, 16)}",
                    "fingerprint": fp,
                    "signature": sig,
                    "command_skeleton": skel[:160],
                    "occurrences": count,
                    "severity": sev,
                    "status": "open",
                    "target_globs": sorted(set(globs)),
                }
            )

    specs.sort(
        key=lambda s: (
            _PRIORITY_RANK.get(str(s["severity"]), 99),
            -int(s["occurrences"]),
            str(s["spec_id"]),
        )
    )
    return specs[:20]


def _collect_top_scars(
    ops_path: Path,
    graveyard_report: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Collect highest-impact active graveyard scars from report and index."""
    by_key: dict[str, dict[str, Any]] = {}

    def _ingest_scar(raw: Mapping[str, Any]) -> None:
        state = str(raw.get("state") or raw.get("status") or "active").strip().lower()
        if raw.get("active") is False or state in _INACTIVE_SCAR_STATES:
            return
        scar_id = str(raw.get("scar_id") or raw.get("id") or raw.get("fingerprint") or "").strip()
        if not scar_id:
            return
        raw_globs = raw.get("owned_globs") or raw.get("globs") or []
        if isinstance(raw_globs, str):
            raw_globs = [raw_globs]
        globs = [normalize_glob(str(g)) for g in raw_globs if normalize_glob(str(g))]
        if not globs:
            globs = _extract_repo_paths(str(raw.get("file_line") or "").split(":")[0])
        hits = int(raw.get("hit_count") or 0) + int(raw.get("firing_count") or 0)
        entry = {
            "scar_id": scar_id,
            "severity": _normalize_priority(raw.get("severity"), default="P2"),
            "title": str(raw.get("title") or raw.get("symptom") or scar_id)[:160],
            "antibody_advice": str(raw.get("antibody_advice") or raw.get("do_instead") or "")[:200],
            "hit_count": int(raw.get("hit_count") or 0),
            "firing_count": int(raw.get("firing_count") or 0),
            "impact_score": hits,
            "owned_globs": sorted(set(globs)),
        }
        prev = by_key.get(scar_id)
        if prev is None or entry["impact_score"] >= prev["impact_score"]:
            by_key[scar_id] = entry

    if isinstance(graveyard_report, Mapping):
        for scar in graveyard_report.get("promoted_scars") or []:
            if isinstance(scar, Mapping):
                _ingest_scar(scar)

    index_data = _read_json_safe(ops_path / "graveyard_scars_index.json")
    if isinstance(index_data, Mapping):
        scars_obj = index_data.get("scars")
        if isinstance(scars_obj, Mapping):
            for scar in scars_obj.values():
                if isinstance(scar, Mapping):
                    _ingest_scar(scar)
        elif isinstance(scars_obj, list):
            for scar in scars_obj:
                if isinstance(scar, Mapping):
                    _ingest_scar(scar)

    ranked = sorted(
        by_key.values(),
        key=lambda s: (
            _SEVERITY_RANK.get(s["severity"], 99),
            -s["impact_score"],
            s["scar_id"],
        ),
    )
    return ranked[:10]


def _collect_underperforming_slices(
    overlay_report: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(overlay_report, Mapping):
        return []
    raw_slices = overlay_report.get("slices_mined") or []
    slices: list[dict[str, Any]] = []
    for item in raw_slices:
        if not isinstance(item, Mapping):
            continue
        role_id = str(item.get("role_id") or "").strip()
        task_family = str(item.get("task_family") or "").strip()
        if not role_id or not task_family:
            continue
        slices.append(
            {
                "role_id": role_id,
                "task_family": task_family,
                "n_attempts": int(item.get("n_attempts") or 0),
                "severity_score": float(item.get("severity_score") or 0.0),
                "reasons": list(item.get("reasons") or []),
            }
        )
    slices.sort(key=lambda s: (-s["severity_score"], s["role_id"], s["task_family"]))
    return slices[:10]


def _safe_recommended_role(candidate: str, default: str = "builder") -> str:
    return candidate if candidate in _DEFAULT_CORE_ROLES else default


def generate_next_wave_plan(
    ops_dir: Path | str,
    *,
    graveyard_report: Mapping[str, Any] | None = None,
    overlay_report: Mapping[str, Any] | None = None,
    shift_report: Mapping[str, Any] | None = None,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    max_lanes: int = 12,
) -> dict[str, Any]:
    """Synthesize a strictly disjoint, repo-grounded, SHA-256-sealed ``next_wave_plan.json``."""
    del shift_report  # Reserved for caller parity.
    ops_path = Path(ops_dir)
    repo_path_raw = Path(repo_root) if repo_root is not None else None
    repo_path = repo_path_raw if (repo_path_raw is not None and repo_path_raw.is_dir()) else None

    arena_gaps = _collect_arena_gaps(ops_path, repo_path=repo_path)
    open_friction_specs = _collect_open_friction_specs(ops_path, repo_path=repo_path)
    top_scars = _collect_top_scars(ops_path, graveyard_report)
    underperforming_slices = _collect_underperforming_slices(overlay_report)

    candidate_lanes: list[dict[str, Any]] = []

    for gap in arena_gaps:
        dom = gap.get("domain")
        role = "verifier" if dom == 2 else "builder"
        candidate_lanes.append(
            {
                "lane_id": f"lane-{_slugify(str(gap['gap_id']), 28)}",
                "title": f"Close arena gap: {gap['task_id']}"[:120],
                "source_kind": "arena_gap",
                "priority": _normalize_priority(gap.get("severity"), "P1"),
                "owned_globs": list(gap.get("owned_globs") or []),
                "rationale": str(gap.get("reason") or "Arena gap detected."),
                "recommended_role": role,
            }
        )

    for spec in open_friction_specs:
        candidate_lanes.append(
            {
                "lane_id": f"lane-{_slugify(str(spec['spec_id']), 28)}",
                "title": f"Resolve friction: {spec['signature']}"[:120],
                "source_kind": "friction_spec",
                "priority": _normalize_priority(spec.get("severity"), "P2"),
                "owned_globs": list(spec.get("target_globs") or []),
                "rationale": (
                    f"{spec['occurrences']} occurrence(s) of {spec['signature']}"
                    + (f" ({spec['command_skeleton']})" if spec.get("command_skeleton") else "")
                ),
                "recommended_role": "builder",
            }
        )

    for scar in top_scars:
        globs = list(scar.get("owned_globs") or [])
        if repo_path is not None and globs:
            globs = _ground_extracted_paths(globs, repo_path)
        candidate_lanes.append(
            {
                "lane_id": f"lane-scar-{_slugify(str(scar['scar_id']), 24)}",
                "title": f"Harden graveyard scar: {scar['title']}"[:120],
                "source_kind": "graveyard_scar",
                "priority": _normalize_priority(scar.get("severity"), "P2"),
                "owned_globs": globs,
                "rationale": str(scar.get("antibody_advice") or scar.get("title") or ""),
                "recommended_role": "verifier",
            }
        )

    for sl in underperforming_slices:
        role_id = str(sl["role_id"])
        task_family = str(sl["task_family"])
        slug = f"{_slugify(role_id, 12)}-{_slugify(task_family, 14)}"
        role_globs: list[str] = []
        if _ROLE_ID_RE.fullmatch(role_id):
            role_glob = f"pcp/roles/{role_id}.md"
            if repo_path is None or _glob_matches_repo(role_glob, repo_path):
                role_globs = [role_glob]
        candidate_lanes.append(
            {
                "lane_id": f"lane-slice-{slug}",
                "title": f"Improve {role_id}/{task_family} slice"[:120],
                "source_kind": "role_slice",
                "priority": "P1" if float(sl["severity_score"]) >= 1.0 else "P2",
                "owned_globs": role_globs,
                "rationale": "; ".join(sl.get("reasons") or ["Underperforming telemetry slice."]),
                "recommended_role": _safe_recommended_role(role_id, default="researcher"),
            }
        )

    ungrounded_candidates: list[dict[str, Any]] = []
    if repo_path is not None:
        grounded_candidates: list[dict[str, Any]] = []
        for lane in candidate_lanes:
            norm_globs = [
                normalize_glob(str(g))
                for g in (lane.get("owned_globs") or [])
                if normalize_glob(str(g))
            ]
            ungrounded_globs = [g for g in norm_globs if not _glob_matches_repo(g, repo_path)]
            is_grounded = bool(norm_globs) and len(ungrounded_globs) == 0
            annotated = dict(lane)
            annotated["owned_globs"] = norm_globs
            annotated["globs_grounded"] = is_grounded
            annotated["ungrounded_globs"] = ungrounded_globs
            if is_grounded:
                grounded_candidates.append(annotated)
            else:
                ungrounded_candidates.append(annotated)
        proposed_lanes = partition_disjoint_lanes(grounded_candidates, max_lanes=max_lanes)
        disjoint_ok, conflicts = verify_lanes_disjoint(proposed_lanes)
        if not disjoint_ok:
            raise RuntimeError(
                f"Generated next_wave_plan failed disjointness check: {conflicts}"
            )
        any_proposed_ungrounded = any(
            not bool(lane.get("globs_grounded", False)) for lane in proposed_lanes
        )
        ungrounded_lane_count = len(ungrounded_candidates)
        if any_proposed_ungrounded:
            globs_grounded: bool | None = False
            disjoint_verified = False
        elif not proposed_lanes and ungrounded_lane_count > 0:
            globs_grounded = False
            disjoint_verified = True
        else:
            globs_grounded = True
            disjoint_verified = True
    else:
        proposed_lanes = partition_disjoint_lanes(candidate_lanes, max_lanes=max_lanes)
        disjoint_ok, conflicts = verify_lanes_disjoint(proposed_lanes)
        if not disjoint_ok:
            raise RuntimeError(
                f"Generated next_wave_plan failed disjointness check: {conflicts}"
            )
        globs_grounded = None
        ungrounded_lane_count = 0
        disjoint_verified = True

    plan: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "dry_run": bool(dry_run),
        "arena_gaps": arena_gaps,
        "open_friction_specs": open_friction_specs,
        "top_scars": top_scars,
        "underperforming_role_slices": underperforming_slices,
        "proposed_lanes": proposed_lanes,
        "globs_grounded": globs_grounded,
        "ungrounded_lane_count": ungrounded_lane_count,
        "ungrounded_candidates": ungrounded_candidates,
        "disjoint_verified": disjoint_verified,
    }
    plan["plan_sha256"] = _sha256_canonical(plan)
    return plan


# ---------------------------------------------------------------------------
# Arena Evaluator Wiring
# ---------------------------------------------------------------------------


def _is_valid_arena_receipt(parsed: Any) -> bool:
    return (
        isinstance(parsed, dict)
        and "domains" in parsed
        and "aggregate_pass_rate" in parsed
    )


def _load_latest_arena_baseline(ops_path: Path) -> ReleaseRunReceipt | dict[str, Any] | None:
    arena_dir = ops_path / "arena"
    if not arena_dir.is_dir():
        return None
    for path in sorted(arena_dir.glob("*.json"), reverse=True):
        parsed = _read_json_safe(path)
        if _is_valid_arena_receipt(parsed):
            return parsed
    return None


def _load_candidate_arena_receipt(
    ops_path: Path,
    proposal: OverlayProposal,
) -> dict[str, Any] | None:
    """Locate a real candidate arena receipt matching this exact proposal."""
    candidates_dir = ops_path / "arena" / "candidates"
    if not candidates_dir.is_dir():
        return None
    expected_id = str(getattr(proposal, "overlay_id", "") or "").strip()
    expected_sha = str(getattr(proposal, "instructions_sha256", "") or "").strip().lower()
    if not expected_id or not expected_sha:
        return None

    preferred = candidates_dir / f"{expected_id}_{expected_sha[:12]}.json"
    if preferred.is_file():
        parsed = _read_json_safe(preferred)
        if _is_valid_arena_receipt(parsed):
            rec_id = parsed.get("overlay_id")
            rec_sha = parsed.get("instructions_sha256")
            if (rec_id is None or str(rec_id).strip() == expected_id) and (
                rec_sha is None or str(rec_sha).strip().lower() == expected_sha
            ):
                return parsed

    for path in sorted(candidates_dir.glob("*.json"), reverse=True):
        if path == preferred:
            continue
        parsed = _read_json_safe(path)
        if not _is_valid_arena_receipt(parsed):
            continue
        rec_id = str(parsed.get("overlay_id") or "").strip()
        rec_sha = str(parsed.get("instructions_sha256") or "").strip().lower()
        if rec_id == expected_id and rec_sha == expected_sha:
            return parsed

    return None


def _build_arena_evaluator(
    arena_mode: str,
    *,
    ops_path: Path,
) -> Callable[[OverlayProposal], Mapping[str, Any]] | None:
    if arena_mode == "skip":

        def _skip_eval(_proposal: OverlayProposal) -> Mapping[str, Any]:
            return {
                "baseline_pass_rate": 0.0,
                "candidate_pass_rate": 0.0,
                "regressed": False,
                "exit_code": 0,
                "evidence_class": "arena_skipped",
            }

        return _skip_eval

    if arena_mode == "full":
        baseline = _load_latest_arena_baseline(ops_path)

        def _full_eval(proposal: OverlayProposal) -> Mapping[str, Any]:
            candidate = _load_candidate_arena_receipt(ops_path, proposal)
            if baseline is not None and candidate is not None:
                comparison = compare_release_receipts(baseline, candidate)
                b_rate = float(baseline.get("aggregate_pass_rate", 0.0))
                c_rate = float(candidate.get("aggregate_pass_rate", 0.0))
                return {
                    "baseline_pass_rate": b_rate,
                    "candidate_pass_rate": c_rate,
                    "regressed": bool(comparison.regressed),
                    "exit_code": int(comparison.exit_code),
                    "evidence_class": "arena_candidate_receipt_verified",
                }
            return {
                "baseline_pass_rate": (
                    float(baseline.get("aggregate_pass_rate", 0.0))
                    if isinstance(baseline, Mapping)
                    else 0.0
                ),
                "candidate_pass_rate": 0.0,
                "regressed": True,
                "exit_code": EXIT_REGRESSION,
                "evidence_class": "unverified_no_candidate_eval",
                "reason": (
                    "full_arena_unverified_no_candidate_eval: candidate proposal "
                    "was not evaluated against baseline in holdout arena"
                ),
            }

        return _full_eval

    # Default "fast": delegate to overlay_evolver's built-in singularity_arena holdout check.
    return None


# ---------------------------------------------------------------------------
# Unified Sleep Consolidation Engine
# ---------------------------------------------------------------------------


def _compute_pareto_bandit_fallback(radar_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Compute a clean ParetoBandit summary from radar per_gear telemetry."""
    per_gear = radar_dict.get("per_gear")
    if not isinstance(per_gear, Mapping):
        return {
            "recommended_gear": None,
            "score": 0.0,
            "mixed_reward": 0.0,
            "lambda_t": 0.0,
            "frontier": [],
            "active_arms": [],
        }

    active_gears = [
        gear
        for gear, stats in per_gear.items()
        if isinstance(stats, Mapping) and int(stats.get("task_count") or 0) > 0
    ]
    if not active_gears:
        return {
            "recommended_gear": None,
            "score": 0.0,
            "mixed_reward": 0.0,
            "lambda_t": 0.0,
            "frontier": [],
            "active_arms": [],
        }

    bandit = ParetoBandit(tradeoff_vector=TradeoffVector.balanced())
    for gear in active_gears:
        stats = per_gear[gear]
        avg_cost = float(stats.get("avg_cost_usd") or 0.001)
        avg_wall = float(stats.get("avg_wall_seconds") or 1.0)
        pass_at_1 = stats.get("pass_at_1")
        bandit.register_arm(
            ArmSpec(
                arm_id=str(gear),
                initial_cost_usd=max(0.0, avg_cost),
                initial_latency_ms=max(1.0, avg_wall * 1000.0),
            )
        )
        bandit.update(
            str(gear),
            direct_reward=float(pass_at_1) if pass_at_1 is not None else 0.5,
            cost_usd=max(0.0, float(stats.get("avg_cost_usd") or 0.0)),
            latency_ms=max(1.0, avg_wall * 1000.0),
        )
    decision = bandit.select_arm()
    return {
        "recommended_gear": decision.arm_id,
        "score": round(decision.score, 6),
        "mixed_reward": round(decision.mixed_reward, 6),
        "lambda_t": round(decision.lambda_t, 6),
        "frontier": [p.to_dict() for p in bandit.pareto_frontier()],
        "active_arms": [str(g) for g in active_gears],
    }


def _has_nonempty_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return bool(path.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return False


def _resolve_friction_candidates_path(ops_path: Path) -> Path:
    """Prefer ``ops_path/runtime/friction_candidates.jsonl`` when non-empty, else ``ops_path/friction_candidates.jsonl``."""
    runtime_cand = ops_path / "runtime" / "friction_candidates.jsonl"
    if _has_nonempty_file(runtime_cand):
        return runtime_cand
    return ops_path / "friction_candidates.jsonl"


_ALLOWED_EVOLUTION_OVERRIDES: frozenset[str] = frozenset(
    {
        "evaluator",
        "baseline_receipt",
        "candidate_after_texts",
        "candidate_target_paths",
        "candidate_paired_samples",
        "e_value_threshold",
        "target_path",
        "artifact_kind",
        "holdout_instances",
        "holdout_texts",
        "state_dir",
        "ledger_path",
        "require_evalue_promote",
        "eval_firewall_hook",
        "rails_checker",
        "auto_revert_hook",
        "contamination_threshold",
    }
)


def _build_evolution_config(
    base_kwargs: Mapping[str, Any],
    overrides: Mapping[str, Any] | None,
) -> EvolutionDaemonConfig:
    """Build ``EvolutionDaemonConfig`` filtering kwargs to live dataclass fields."""
    valid_fields = {f.name for f in dataclasses.fields(EvolutionDaemonConfig)}
    merged: dict[str, Any] = {k: v for k, v in base_kwargs.items() if k in valid_fields}
    if overrides:
        for key, value in overrides.items():
            if key in _ALLOWED_EVOLUTION_OVERRIDES and key in valid_fields:
                merged[key] = value
    return EvolutionDaemonConfig(**merged)


def _run_autophagy_stagnation_step(
    ops_path: Path,
    *,
    enabled: bool,
    max_non_dominating_releases: int,
) -> dict[str, Any]:
    """Run autophagy stagnation composting for non-dominating overlays/organs."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "stagnant_overlays": [],
            "stagnant_organs": [],
        }
    try:
        from fractalpus.consolidation import autophagy as _autophagy_mod

        detector = getattr(_autophagy_mod, "detect_stagnant_overlays_and_organs", None)
        if detector is None:
            return {
                "enabled": True,
                "status": "unavailable",
                "stagnant_overlays": [],
                "stagnant_organs": [],
            }
        result = detector(
            ops_path,
            max_non_dominating_releases=max_non_dominating_releases,
        )
        return {"enabled": True, "status": "ok", **dict(result)}
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "warning",
            "warning": f"autophagy_stagnation_failed:{type(exc).__name__}:{exc}",
            "stagnant_overlays": [],
            "stagnant_organs": [],
        }


def _extract_trace_examples(traces_file: Path) -> list[Any]:
    """Extract distinct ``(exit_code, duration_ms) -> passed`` TraceExamples."""
    if not traces_file.is_file():
        return []
    from fractalpus.invention_synthesizer import TraceExample

    seen: set[tuple[int, int]] = set()
    examples: list[Any] = []
    for row in _iter_jsonl_safe(traces_file):
        raw_exit = row.get("exit_code")
        if raw_exit is None or isinstance(raw_exit, bool):
            continue
        try:
            exit_code = int(raw_exit)
            duration_ms = int(float(row.get("duration_ms") or 0))
        except (TypeError, ValueError):
            continue
        key = (exit_code, duration_ms)
        if key in seen:
            continue
        seen.add(key)
        examples.append(
            TraceExample(
                inputs={"exit_code": exit_code, "duration_ms": duration_ms},
                output=(exit_code == 0),
            )
        )
    return examples


def _run_invention_synthesizer_step(
    ops_path: Path,
    *,
    traces_path: Path | str | None,
    enabled: bool,
    dry_run: bool,
    repo_id: str,
) -> dict[str, Any]:
    """Mine repeated trace/gate motifs into a verified Tier-2 SmartScript capsule."""
    if not enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "examples_extracted": 0,
            "verified": False,
            "candidate": None,
        }
    traces_file = (
        Path(traces_path) if traces_path is not None else ops_path / "cognitive_traces.jsonl"
    )
    try:
        from fractalpus import invention_synthesizer as _inv_mod

        synth_fn = getattr(_inv_mod, "synthesize_tier2_smartscript_candidate", None)
        if synth_fn is None:
            return {
                "enabled": True,
                "status": "unavailable",
                "examples_extracted": 0,
                "verified": False,
                "candidate": None,
            }
        examples = _extract_trace_examples(traces_file)
        if len(examples) < 2:
            return {
                "enabled": True,
                "status": "skipped_insufficient_examples",
                "examples_extracted": len(examples),
                "verified": False,
                "candidate": None,
            }
        safe_repo_id = _slugify(repo_id, 64) or "fractalpus"
        capsule_dir = None if dry_run else (ops_path / "evolution" / "capsules")
        result = synth_fn(
            examples,
            ("exit_code", "duration_ms"),
            name="sleep_trace_gate",
            repo_id=safe_repo_id,
            archive_dir=capsule_dir,
        )
        return {
            "enabled": True,
            "status": "ok" if result.get("verified") else "unverified",
            "examples_extracted": len(examples),
            **dict(result),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "warning",
            "warning": f"invention_synthesizer_failed:{type(exc).__name__}:{exc}",
            "examples_extracted": 0,
            "verified": False,
            "candidate": None,
        }


def _run_evolution_step(
    effective_repo: Path,
    ops_path: Path,
    *,
    dry_run: bool,
    shadow_active: bool,
    generations: int,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run bounded GEPA+DGM evolution with optional shadow-worktree isolation."""
    bounded_generations = max(0, int(generations))
    use_shadow_wt = bool(shadow_active and not dry_run)
    try:
        if dry_run:
            with tempfile.TemporaryDirectory(prefix="fp_evo_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                cfg = _build_evolution_config(
                    {
                        "repo_root": effective_repo,
                        "ops_dir": ops_path,
                        "state_dir": tmp_path / "state",
                        "ledger_path": tmp_path / "evolution_daemon_ledger.jsonl",
                        "generations": bounded_generations,
                        "dry_run": True,
                        "open_pr": False,
                        "no_jev": True,
                        "shadow_mode": shadow_active,
                        "use_shadow_worktree": False,
                    },
                    overrides,
                )
                return run_evolution_daemon(cfg).to_dict()
        cfg = _build_evolution_config(
            {
                "repo_root": effective_repo,
                "ops_dir": ops_path,
                "state_dir": ops_path / "evolution" / "state",
                "ledger_path": ops_path / "evolution_daemon_ledger.jsonl",
                "generations": bounded_generations,
                "dry_run": False,
                "open_pr": False,
                "no_jev": True,
                "shadow_mode": shadow_active,
                "use_shadow_worktree": use_shadow_wt,
            },
            overrides,
        )
        return run_evolution_daemon(cfg).to_dict()
    except ValueError:
        if shadow_active and not dry_run:
            raise
        return {
            "enabled": True,
            "status": "warning",
            "error_type": "ValueError",
            "failed_closed": True,
            "generations_completed": 0,
            "promoted_count": 0,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "enabled": True,
            "status": "warning",
            "error_type": type(exc).__name__,
            "failed_closed": True,
            "warning": f"evolution_daemon_failed:{type(exc).__name__}:{exc}",
            "generations_completed": 0,
            "promoted_count": 0,
        }


def run_sleep_consolidation(
    ops_dir: Path | str,
    shifts_dir: Path | str | None = None,
    *,
    archive_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    arena_mode: str = "fast",
    fetch_gh_bugs: bool = False,
    watch_ttl_hours: float = 12.0,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    traces_path: Path | str | None = None,
    smartscripts_dir: Path | str | None = None,
    extra_proposals: Sequence[OverlayProposal] = (),
    pid_alive_fn: Callable[[int], bool] | None = None,
    min_trace_occurrences: int = 3,
    max_smartscript_candidates: int = 8,
    max_next_wave_lanes: int = 12,
    enable_entropy_reaper: bool = True,
    enable_immune_loop: bool = True,
    enable_evolution: bool = True,
    enable_pareto_radar: bool = True,
    evolution_generations: int = 1,
    shadow_mode: bool = False,
    live_evolution: bool = False,
    enable_autophagy_stagnation: bool = True,
    max_non_dominating_releases: int = 2,
    enable_invention_synthesizer: bool = True,
    evolution_config_overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all consolidation loops and emit a SHA-256-sealed unified receipt."""
    if arena_mode not in VALID_ARENA_MODES:
        raise ValueError(
            f"Unsupported arena_mode {arena_mode!r}; expected one of {VALID_ARENA_MODES}"
        )

    t0 = time.perf_counter()
    ops_path = Path(ops_dir)
    resolved_shifts = (
        Path(shifts_dir) if shifts_dir is not None else _resolve_default_shifts_dir(ops_path)
    )
    resolved_repo = Path(repo_root) if repo_root is not None else None
    effective_repo = resolved_repo if resolved_repo is not None else ops_path.parent

    # 1. Graveyard antibody harvesting (NC-RSI-1 fail-closed)
    graveyard_report: GraveyardHarvestReport = harvest_graveyard_antibodies(
        ops_path,
        repo_root=resolved_repo,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        dry_run=dry_run,
        fetch_gh_bugs=fetch_gh_bugs,
    )
    graveyard_dict = graveyard_report.to_dict()

    # 2. Cognitive-trace to SmartScripts compilation (2x shadow parity)
    smartscripts_report: TraceCompilerReport = compile_traces_to_smartscripts(
        ops_path,
        repo_root=resolved_repo,
        traces_path=traces_path,
        smartscripts_dir=smartscripts_dir,
        dry_run=dry_run,
        min_occurrences=min_trace_occurrences,
        max_candidates=max_smartscript_candidates,
    )
    smartscripts_dict = smartscripts_report.to_dict()

    # 3. Bounded GEPA specialization overlays (3-gate promotion)
    arena_evaluator = _build_arena_evaluator(arena_mode, ops_path=ops_path)
    overlay_report: OverlayEvolutionReport = evolve_specialization_overlays(
        ops_path,
        repo_root=resolved_repo,
        dry_run=dry_run,
        arena_evaluator=arena_evaluator,
        extra_proposals=extra_proposals,
    )
    overlays_dict = overlay_report.to_dict()

    # 4. Shift/watch compaction & read-only cost telemetry
    compaction_dict = run_shift_compaction(
        ops_path,
        resolved_shifts,
        archive_dir=archive_dir,
        dry_run=dry_run,
        ttl_hours=watch_ttl_hours,
        pid_alive_fn=pid_alive_fn,
    )

    # 5. Next-wave seeder (strictly disjoint plan)
    next_wave_plan = generate_next_wave_plan(
        ops_path,
        graveyard_report=graveyard_dict,
        overlay_report=overlays_dict,
        shift_report=compaction_dict,
        repo_root=resolved_repo,
        dry_run=dry_run,
        max_lanes=max_next_wave_lanes,
    )

    # 6. Sleep Autophagy Entropy-Reaper PR Bot
    entropy_reaper_dict: dict[str, Any]
    if enable_entropy_reaper:
        try:
            reaper_plan = run_entropy_reaper_bot(
                effective_repo,
                dry_run=dry_run,
                open_pr=False,
                ops_dir=ops_path,
                enable_jev=False,
            )
            entropy_reaper_dict = reaper_plan.to_dict()
        except Exception as exc:  # noqa: BLE001
            entropy_reaper_dict = {
                "enabled": True,
                "status": "warning",
                "warning": f"entropy_reaper_failed:{type(exc).__name__}:{exc}",
                "findings": [],
                "safe_auto_pr_count": 0,
                "total_estimated_lines_removed": 0,
            }
    else:
        entropy_reaper_dict = {
            "enabled": False,
            "status": "disabled",
            "findings": [],
            "safe_auto_pr_count": 0,
            "total_estimated_lines_removed": 0,
        }

    # 7. Friction-to-PR Immune Engine
    immune_loop_dict: dict[str, Any]
    if enable_immune_loop:
        friction_candidates_path = _resolve_friction_candidates_path(ops_path)
        if not _has_nonempty_file(friction_candidates_path):
            immune_loop_dict = {
                "enabled": True,
                "status": "skipped_no_friction_candidates",
                "friction_candidates_path": str(friction_candidates_path),
                "packet_count": 0,
                "packets": [],
            }
        else:
            try:
                if dry_run:
                    with tempfile.TemporaryDirectory(prefix="fp_immune_") as tmp_dir:
                        immune_loop_dict = run_immune_cycle(
                            effective_repo,
                            ops_dir=ops_path,
                            live_jev=False,
                            output_path=Path(tmp_dir) / "immune_report.json",
                        )
                else:
                    immune_loop_dict = run_immune_cycle(
                        effective_repo,
                        ops_dir=ops_path,
                        live_jev=False,
                    )
            except Exception as exc:  # noqa: BLE001
                immune_loop_dict = {
                    "enabled": True,
                    "status": "warning",
                    "warning": f"immune_loop_failed:{type(exc).__name__}:{exc}",
                    "packet_count": 0,
                    "packets": [],
                }
    else:
        immune_loop_dict = {
            "enabled": False,
            "status": "disabled",
            "packet_count": 0,
            "packets": [],
        }

    # 7b. Autophagy Stagnation Composting & Invention Synthesizer Candidate Mining
    autophagy_stagnation_dict = _run_autophagy_stagnation_step(
        ops_path,
        enabled=enable_autophagy_stagnation,
        max_non_dominating_releases=max_non_dominating_releases,
    )
    invention_synthesizer_dict = _run_invention_synthesizer_step(
        ops_path,
        traces_path=traces_path,
        enabled=enable_invention_synthesizer,
        dry_run=dry_run,
        repo_id=effective_repo.name or "fractalpus",
    )

    # 8. Bounded GEPA+DGM Evolution Cycle
    evolution_dict: dict[str, Any]
    if enable_evolution:
        effective_overrides = dict(evolution_config_overrides or {})
        synth_cand = invention_synthesizer_dict.get("candidate")
        if (
            live_evolution
            and invention_synthesizer_dict.get("verified")
            and isinstance(synth_cand, Mapping)
            and "candidate_after_texts" not in effective_overrides
        ):
            cand_text = synth_cand.get("candidate_text")
            cand_target = synth_cand.get("target_path")
            if isinstance(cand_text, str) and cand_text:
                effective_overrides["candidate_after_texts"] = (cand_text,)
            if isinstance(cand_target, str) and cand_target:
                effective_overrides.setdefault("candidate_target_paths", (cand_target,))
                effective_overrides.setdefault("target_path", cand_target)
            effective_overrides.setdefault(
                "artifact_kind", str(synth_cand.get("artifact_kind") or "smartscript_param")
            )
        evolution_dict = _run_evolution_step(
            effective_repo,
            ops_path,
            dry_run=dry_run,
            shadow_active=bool(shadow_mode or live_evolution),
            generations=evolution_generations,
            overrides=effective_overrides,
        )
    else:
        evolution_dict = {
            "enabled": False,
            "status": "disabled",
            "generations_completed": 0,
            "promoted_count": 0,
        }

    # 9. Pareto Vitals Radar + ParetoBandit
    pareto_radar_dict: dict[str, Any]
    pareto_bandit_dict: dict[str, Any]
    if enable_pareto_radar:
        try:
            radar_result = compute_pareto_radar(
                repo_root=effective_repo,
                ops_dir=ops_path,
                shifts_dir=resolved_shifts,
            )
            pareto_radar_dict = dict(radar_result)
            raw_bandit = radar_result.get("pareto_bandit")
            if isinstance(raw_bandit, Mapping):
                pareto_bandit_dict = dict(raw_bandit)
            else:
                pareto_bandit_dict = _compute_pareto_bandit_fallback(radar_result)
        except Exception as exc:  # noqa: BLE001
            pareto_radar_dict = {
                "enabled": True,
                "status": "warning",
                "warning": f"pareto_radar_failed:{type(exc).__name__}:{exc}",
            }
            pareto_bandit_dict = {
                "recommended_gear": None,
                "score": 0.0,
                "mixed_reward": 0.0,
                "lambda_t": 0.0,
                "frontier": [],
                "active_arms": [],
                "status": "warning",
                "warning": f"pareto_bandit_failed:{type(exc).__name__}:{exc}",
            }
    else:
        pareto_radar_dict = {"enabled": False, "status": "disabled"}
        pareto_bandit_dict = {
            "enabled": False,
            "status": "disabled",
            "recommended_gear": None,
            "frontier": [],
            "active_arms": [],
        }

    rails_sc = overlays_dict.get("immutable_rails_self_check") or {}
    rails_ok = bool(rails_sc.get("ok", False))
    approved_rails_ok = all(
        bool(ev.get("rails_ok", False))
        for ev in (overlays_dict.get("evaluations") or [])
        if isinstance(ev, Mapping) and ev.get("approved") is True
    )
    shift_comp = compaction_dict.get("shift_compaction") or {}
    compaction_integrity_ok = (
        True
        if dry_run or not shift_comp.get("archives_written")
        else bool(shift_comp.get("verified_integrity", False))
    )
    disjoint_ok = bool(next_wave_plan.get("disjoint_verified", False))
    all_gates_ok = bool(
        rails_ok and approved_rails_ok and compaction_integrity_ok and disjoint_ok
    )

    wall_clock_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    mode = "dry_run" if dry_run else "apply"
    evidence_class = "dry_run_read_only" if dry_run else "live_local_os_or_fs"

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "evidence_class": evidence_class,
        "arena_mode": arena_mode,
        "evaluated_utc": _utc_now_iso(),
        "wall_clock_ms": wall_clock_ms,
        "graveyard": graveyard_dict,
        "smartscripts": smartscripts_dict,
        "overlays": overlays_dict,
        "compaction": compaction_dict,
        "next_wave_plan": next_wave_plan,
        "entropy_reaper": entropy_reaper_dict,
        "immune_loop": immune_loop_dict,
        "autophagy_stagnation": autophagy_stagnation_dict,
        "invention_synthesizer": invention_synthesizer_dict,
        "evolution": evolution_dict,
        "pareto_radar": pareto_radar_dict,
        "pareto_bandit": pareto_bandit_dict,
        "all_gates_ok": all_gates_ok,
    }
    receipt["receipt_sha256"] = _sha256_canonical(receipt)
    return receipt


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _format_text_summary(receipt: Mapping[str, Any]) -> str:
    grav = receipt["graveyard"]
    ss = receipt["smartscripts"]
    ovl = receipt["overlays"]
    comp = receipt["compaction"]["shift_compaction"]
    wp = receipt["compaction"]["watch_pruning"]
    nwp = receipt["next_wave_plan"]
    return "\n".join(
        [
            (
                f"sleep_consolidation ({receipt['mode']}, arena={receipt['arena_mode']}) "
                f"gates_ok={receipt['all_gates_ok']} wall_ms={receipt['wall_clock_ms']}"
            ),
            (
                f"  graveyard: seen={grav['candidates_seen']} promoted={grav['scars_promoted']} "
                f"rejected={grav['scars_rejected_unverified']} active={grav['active_scars_count']}"
            ),
            (
                f"  smartscripts: lines={ss['lines_scanned']} compiled={ss['candidates_compiled']} "
                f"verified={ss['candidates_shadow_verified']} written={len(ss['skills_written'])}"
            ),
            (
                f"  overlays: slices={len(ovl['slices_mined'])} proposals={ovl['proposals_generated']} "
                f"promoted={ovl['promoted_count']} rejected={ovl['rejected_count']}"
            ),
            (
                f"  compaction: shifts_eligible={comp['eligible_retired_count']} "
                f"active_preserved={comp['active_preserved_count']} watches_pruned={wp['pruned_count']}"
            ),
            (
                f"  next_wave_plan: lanes={len(nwp['proposed_lanes'])} "
                f"disjoint_verified={nwp['disjoint_verified']} sha256={nwp['plan_sha256'][:12]}"
            ),
            f"  receipt_sha256: {receipt['receipt_sha256']}",
        ]
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Fractalpus Wave 6 Sleep Consolidation & Living Brain Engine."
    )
    parser.add_argument(
        "--ops-dir",
        default=".ops",
        help="Path to .ops directory (default: .ops).",
    )
    parser.add_argument(
        "--shifts-dir",
        default=None,
        help="Path to shifts directory (defaults to paths.shifts_dir in fractalpus.json or <ops-dir>/shifts).",
    )
    parser.add_argument(
        "--archive-dir",
        default=None,
        help="Path to archive directory (defaults to <shifts-dir>/archive).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview all consolidation loops without mutating ops/shifts (default).",
    )
    mode_group.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="Apply consolidation mutations atomically.",
    )
    parser.set_defaults(dry_run=True)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional output path to write the unified receipt JSON atomically.",
    )
    parser.add_argument(
        "--next-wave-out",
        default=None,
        help="Optional output path to write next_wave_plan.json atomically.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path (default: .).",
    )
    parser.add_argument(
        "--arena-mode",
        choices=VALID_ARENA_MODES,
        default="fast",
        help="Overlay holdout arena evaluation mode: fast, full, or skip (default: fast).",
    )
    parser.add_argument(
        "--fetch-gh-bugs",
        action="store_true",
        help="Attempt to fetch closed GitHub type:bug issues for scar harvesting.",
    )
    parser.add_argument(
        "--watch-ttl-hours",
        type=float,
        default=12.0,
        help="TTL in hours for pruning bus watches without an explicit PID (default: 12.0).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for unified Wave 6 sleep consolidation."""
    args = _build_parser().parse_args(argv)
    ops_dir = Path(args.ops_dir)
    shifts_dir = (
        Path(args.shifts_dir) if args.shifts_dir else _resolve_default_shifts_dir(ops_dir)
    )
    archive_dir = Path(args.archive_dir) if args.archive_dir else None
    repo_root = Path(args.repo_root)

    receipt = run_sleep_consolidation(
        ops_dir,
        shifts_dir,
        archive_dir=archive_dir,
        repo_root=repo_root,
        dry_run=bool(args.dry_run),
        arena_mode=str(args.arena_mode),
        fetch_gh_bugs=bool(args.fetch_gh_bugs),
        watch_ttl_hours=float(args.watch_ttl_hours),
    )

    if args.out:
        _atomic_write_json(Path(args.out), receipt)
    if args.next_wave_out:
        _atomic_write_json(Path(args.next_wave_out), receipt["next_wave_plan"])

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(_format_text_summary(receipt))

    return 0 if receipt["all_gates_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
