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
import ast
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
import dataclasses
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from fractalpus.arena.singularity_arena import (
    EXIT_REGRESSION,
    ReleaseRunReceipt,
    compare_release_receipts,
)
from fractalpus.autophagy.entropy_reaper_bot import run_entropy_reaper_bot
from fractalpus.consolidation.expensive_success import scan_expensive_successes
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
from fractalpus.consolidation.semantic_correction import run_semantic_correction_pass
from fractalpus.consolidation.shift_compactor import run_shift_compaction
from fractalpus.economics.pareto_bandit import ArmSpec, ParetoBandit, TradeoffVector
from fractalpus.effective_work import is_live_event, observed_savings
from fractalpus.eval.consequential_perturbation import (
    build_flattening_realm_pack,
    canonical_semantic_state_digest,
    evaluate_flattening_realm,
    score_intervention_outcome,
    should_trigger_intelligence,
)
from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon
from fractalpus.immune.immune_loop import run_immune_cycle
from fractalpus.smartscripts.taste_sauce_compiler import scan_and_compile_taste_sauce
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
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
    "compute_wave_tagged_autophagy_candidates",
    "normalize_glob",
    "globs_overlap",
    "verify_lanes_disjoint",
    "partition_disjoint_lanes",
    "generate_next_wave_plan",
    "run_sleep_consolidation",
    "run_post_wave_consolidation",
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
        wave_autophagy = compute_wave_tagged_autophagy_candidates(ops_path, min_waves=2)
        payload = {"enabled": True, "status": "ok", **dict(result), "wave_autophagy": wave_autophagy}
        if wave_autophagy.get("quarantined"):
            raw_candidates = payload.get("stagnant_candidates")
            filtered_candidates = (
                [
                    item
                    for item in raw_candidates
                    if isinstance(item, dict)
                    and str(item.get("kind") or "").lower() != "organ"
                    and "organ_id" not in item
                ]
                if isinstance(raw_candidates, list)
                else []
            )
            payload["stagnant_candidates"] = filtered_candidates
            payload["stagnant_count"] = len(filtered_candidates)
            payload["compost_ids"] = [
                str(item["id"]) for item in filtered_candidates if isinstance(item.get("id"), str)
            ]
            payload["borax_shelfware_organs"] = []
            payload["borax_shelfware_count"] = 0
            payload["quarantined"] = True
            payload["quarantine_reason"] = wave_autophagy.get("quarantine_reason")
        return payload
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

    # 10. Unified Sleep Brain & THE_LEGIBLE_NET Learning Loop (#2684, #2685, #2701, #2704)
    expensive_success_dict = scan_expensive_successes(
        ops_path,
        traces_path=traces_path,
    )
    taste_sauce_dict = scan_and_compile_taste_sauce(
        ops_path,
        traces_path=traces_path,
    )
    semantic_correction_dict = run_semantic_correction_pass(
        ops_path,
        graveyard_report=graveyard_dict,
        dry_run=dry_run,
    )

    # Clock-Entropy Firewall: strip volatile wall-clock timestamps before hashing semantic state
    semantic_state_snapshot = {
        "graveyard_active": graveyard_dict.get("active_scars_count", 0),
        "smartscripts_written": sorted(smartscripts_dict.get("skills_written") or []),
        "overlays_promoted": overlays_dict.get("promoted_count", 0),
        "expensive_success_ids": sorted(
            str(f.get("task_id") or "") for f in (expensive_success_dict.get("findings") or [])
        ),
        "taste_dag_hashes": sorted(
            str(c.get("dag_sha256") or "") for c in (taste_sauce_dict.get("compiled") or [])
        ),
        "semantic_families": sorted(semantic_correction_dict.get("affected_families") or []),
        "semantic_superseded": semantic_correction_dict.get("superseded_count", 0),
    }
    prev_digest_path = ops_path / "consolidation" / "semantic_state_digest.txt"
    prev_digest: str | None = None
    if prev_digest_path.is_file():
        try:
            prev_digest = prev_digest_path.read_text(encoding="utf-8").strip() or None
        except OSError:
            prev_digest = None
    trigger_intel, semantic_state_digest, clock_firewall_reason = should_trigger_intelligence(
        prev_digest, semantic_state_snapshot
    )
    if not dry_run:
        try:
            prev_digest_path.parent.mkdir(parents=True, exist_ok=True)
            prev_digest_path.write_text(semantic_state_digest + "\n", encoding="utf-8")
        except OSError:
            pass

    # SS-31 Intervention-Aware Credit: credit prevented failures from guard/scar saves
    guard_saves = int(graveyard_dict.get("scars_promoted", 0)) + int(
        immune_loop_dict.get("packet_count", 0)
    )
    intervention_credit_dict = score_intervention_outcome(
        predicted_risk=0.85 if guard_saves > 0 else 0.15,
        intervention_taken=guard_saves > 0,
        final_outcome="ok" if all_gates_ok else "failed",
    )

    # 7-Noul Flattening Realm pre-flight on candidate promotions
    flattening_pack = build_flattening_realm_pack(
        asked="Consolidate sleep brain learning without calcifying judgment or inventing caps",
        plan=(
            f"expensive_success={expensive_success_dict['expensive_success_count']}, "
            f"taste_checkpoints={taste_sauce_dict['total_taste_checkpoints']}, "
            f"semantic_updates={semantic_correction_dict['propagated_count']}"
        ),
    )
    flattening_eval = evaluate_flattening_realm(
        {
            "does_less_or_defers": "no",
            "replaces_intelligence_with_fixed_rule": "no",
            "reduces_independent_minds": "no",
            "serializes_parallel_work": "no",
            "adds_unasked_approval_or_hold": "no",
            "invents_uncited_number": "no",
            "drops_working_property": "no" if all_gates_ok else "yes",
        }
    ).to_dict()
    all_gates_ok = bool(all_gates_ok and flattening_eval["decision"] != "hold")

    # Unified octopus_brain profile/cycle signal (safe import/fallback)
    octopus_brain_signal: dict[str, Any]
    try:
        from fractalpus.octopus_brain import engine as _octo_engine  # type: ignore[import-not-found]

        octopus_brain_signal = {
            "available": True,
            "module": getattr(_octo_engine, "__name__", "fractalpus.octopus_brain.engine"),
            "status": "linked",
        }
    except Exception as exc:  # noqa: BLE001
        octopus_brain_signal = {
            "available": False,
            "status": f"fallback:{type(exc).__name__}",
        }

    legible_scoreboard_line = (
        f"LEGIBLE_NET | digest={semantic_state_digest[:12]} | "
        f"trigger={trigger_intel} ({clock_firewall_reason}) | "
        f"exp_success={expensive_success_dict['expensive_success_count']} | "
        f"taste_ckpts={taste_sauce_dict['total_taste_checkpoints']} | "
        f"sem_corr={semantic_correction_dict['propagated_count']}+{semantic_correction_dict['superseded_count']}sup | "
        f"ss31={intervention_credit_dict['credit_class']} | "
        f"flattening={flattening_eval['decision']} | gates_ok={all_gates_ok}"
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
        "expensive_success": expensive_success_dict,
        "taste_sauce_compiler": taste_sauce_dict,
        "semantic_correction": semantic_correction_dict,
        "clock_entropy_firewall": {
            "should_trigger_intelligence": trigger_intel,
            "semantic_state_digest": semantic_state_digest,
            "reason": clock_firewall_reason,
        },
        "intervention_credit": intervention_credit_dict,
        "flattening_realm": {
            "pack": flattening_pack,
            "evaluation": flattening_eval,
        },
        "octopus_brain_signal": octopus_brain_signal,
        "semantic_state_digest": semantic_state_digest,
        "legible_scoreboard_line": legible_scoreboard_line,
        "all_gates_ok": all_gates_ok,
    }
    receipt["receipt_sha256"] = _sha256_canonical(receipt)
    return receipt


# ---------------------------------------------------------------------------
# Post-Wave Sleep Consolidation (<60s Budgeted 4-Stage Pipeline)
# ---------------------------------------------------------------------------

_POST_WAVE_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {"ctypes", "pickle", "marshal", "pty", "socket"}
)
_POST_WAVE_FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {"eval", "exec", "compile", "__import__"}
)
_POST_WAVE_TRIVIAL_NOOPS: frozenset[str] = frozenset(
    {"echo", "true", "pass", ":", "nop"}
)
_POST_WAVE_SECRET_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|password|passwd|bearer\s+[A-Za-z0-9._-]{8,}|"
    r"ghp_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{10,}|AKIA[0-9A-Z]{16}|\.env\b)"
)
_POST_WAVE_DESTRUCTIVE_RE = re.compile(
    r"(?i)(?:rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|git\s+push\s+.*(?:--force|-f\b)|"
    r"git\s+reset\s+--hard|\beval\s*\(|\bexec\s*\(|shell\s*=\s*True|\$\(|`|&&|\|\||;|\|)"
)
_POST_WAVE_GEARS: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")


def _publish_immutable_text(path: Path, text: str) -> None:
    """Expose a complete artifact without replacing a concurrent publisher's file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(normalized)
            fh.flush()
            os.fsync(fh.fileno())
        # A same-directory link atomically creates the name or raises FileExistsError.
        os.link(tmp_name, path)
    finally:
        os.unlink(tmp_name)


def _next_script_version(skill_dir: Path) -> int:
    """Skip orphaned artifacts from interrupted publications as well as complete versions."""
    highest = 0
    for path in skill_dir.glob("v*"):
        match = re.fullmatch(r"v(\d+)(?:\.manifest\.json|(?:_script)?\.py)", path.name)
        if match:
            highest = max(highest, int(match[1]))
    return highest + 1


def _append_jsonl_line(path: Path, record: Mapping[str, Any]) -> None:
    """Append a single compact JSONL line, creating parent directories if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), default=str) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()


def _is_trajectory_failed(row: Mapping[str, Any]) -> bool:
    verification = row.get("verification")
    if isinstance(verification, Mapping) and verification.get("passed") is False:
        return True
    if row.get("succeeded") is False:
        return True
    status = str(row.get("status") or "").strip().lower()
    if status in {"failed", "error"}:
        return True
    steps = row.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            if step.get("succeeded") is False:
                return True
            exit_code = step.get("exit_code")
            expected = step.get("expected_exit_code", 0)
            if (
                isinstance(exit_code, int)
                and not isinstance(exit_code, bool)
                and isinstance(expected, int)
                and not isinstance(expected, bool)
                and exit_code != expected
            ):
                return True
    return False


def _extract_steps_from_wal_row(
    row: Mapping[str, Any],
    *,
    step_cls: Any,
) -> tuple[str, str, list[Any]]:
    """Normalize a WAL record into ``(workflow_name, trajectory_id, list[SmartScriptStep])``."""
    traj_id = str(row.get("trajectory_id") or row.get("id") or row.get("session_id") or "")
    workflow_name = str(
        row.get("workflow_name")
        or row.get("workflow")
        or row.get("skill_id")
        or row.get("tool_name")
        or ""
    ).strip()

    raw_steps = row.get("steps")
    steps: list[Any] = []
    if isinstance(raw_steps, list) and raw_steps:
        for idx, raw_step in enumerate(raw_steps):
            if not isinstance(raw_step, Mapping):
                continue
            step_kind = str(raw_step.get("step_kind") or "shell")
            modality = str(raw_step.get("modality") or ("terminal" if step_kind == "shell" else "tool"))
            params = dict(raw_step.get("params") or {})
            action = str(raw_step.get("action") or "")
            if step_kind == "shell" and "argv" not in params:
                cmd = params.get("command") or action
                if isinstance(cmd, list):
                    params["argv"] = [str(x) for x in cmd if str(x)]
                elif isinstance(cmd, str) and cmd.strip():
                    try:
                        params["argv"] = shlex.split(cmd)
                    except ValueError:
                        params["argv"] = cmd.split()
            if not action and isinstance(params.get("argv"), list) and params["argv"]:
                action = " ".join(str(x) for x in params["argv"])
            expected_exit = raw_step.get("expected_exit_code", 0)
            if type(expected_exit) is not int:
                expected_exit = 0
            steps.append(
                step_cls(
                    step_index=int(raw_step.get("step_index", idx)),
                    step_kind=step_kind,
                    modality=modality,
                    action=action,
                    params=params,
                    expected_exit_code=expected_exit,
                )
            )
    elif isinstance(row.get("commands"), list) and row["commands"]:
        for idx, cmd in enumerate(row["commands"]):
            if isinstance(cmd, list):
                argv = [str(x) for x in cmd if str(x)]
            elif isinstance(cmd, str) and cmd.strip():
                try:
                    argv = shlex.split(cmd)
                except ValueError:
                    argv = cmd.split()
            else:
                continue
            if not argv:
                continue
            steps.append(
                step_cls(
                    step_index=idx,
                    step_kind="shell",
                    modality="terminal",
                    action=" ".join(argv),
                    params={"argv": argv},
                    expected_exit_code=0,
                )
            )
    else:
        single_cmd = row.get("command") or row.get("action") or row.get("tool_name")
        if isinstance(single_cmd, list) and single_cmd:
            argv = [str(x) for x in single_cmd if str(x)]
            if argv:
                steps.append(
                    step_cls(
                        step_index=0,
                        step_kind="shell",
                        modality="terminal",
                        action=" ".join(argv),
                        params={"argv": argv},
                        expected_exit_code=0,
                    )
                )
        elif isinstance(single_cmd, str) and single_cmd.strip():
            try:
                argv = shlex.split(single_cmd)
            except ValueError:
                argv = single_cmd.split()
            if argv:
                steps.append(
                    step_cls(
                        step_index=0,
                        step_kind="shell",
                        modality="terminal",
                        action=" ".join(argv),
                        params={"argv": argv},
                        expected_exit_code=0,
                    )
                )

    if not workflow_name and steps:
        first_argv = (steps[0].params or {}).get("argv")
        if isinstance(first_argv, list) and first_argv:
            workflow_name = "-".join(str(x) for x in first_argv[:2])
        else:
            workflow_name = steps[0].action[:48]
    return workflow_name, traj_id, steps


def _check_motif_steps_safety(
    steps: Sequence[Any],
    *,
    validate_step_safety_fn: Callable[[Any], tuple[bool, str]],
) -> tuple[bool, str]:
    if not steps:
        return False, "empty_steps"
    all_noop = True
    for step in steps:
        ok, reason = validate_step_safety_fn(step)
        if not ok:
            return False, f"compiler_safety: {reason}"
        params = step.params or {}
        if params.get("shell") is True:
            return False, "forbidden_shell_true"
        texts: list[str] = [str(step.action or "")]
        argv = params.get("argv")
        if isinstance(argv, list):
            texts.extend(str(a) for a in argv)
            if argv and str(argv[0]).strip().lower() not in _POST_WAVE_TRIVIAL_NOOPS:
                all_noop = False
        elif str(step.action or "").strip().lower().split(" ", 1)[0] not in _POST_WAVE_TRIVIAL_NOOPS:
            all_noop = False
        for k, v in params.items():
            if k == "argv":
                continue
            texts.append(f"{k}={v}")
        joined = " ".join(texts)
        if _POST_WAVE_SECRET_RE.search(joined):
            return False, "forbidden_secret_or_env"
        if _POST_WAVE_DESTRUCTIVE_RE.search(joined):
            return False, "forbidden_destructive_or_injection_pattern"
    if all_noop:
        return False, "trivial_noop_only"
    return True, "ok"


def _validate_post_wave_script_ast(source: str) -> tuple[bool, str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, f"ast_syntax_error: {exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _POST_WAVE_FORBIDDEN_IMPORTS:
                    return False, f"forbidden_import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in _POST_WAVE_FORBIDDEN_IMPORTS:
                return False, f"forbidden_import_from: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _POST_WAVE_FORBIDDEN_CALLS:
                return False, f"forbidden_call: {node.func.id}"
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return False, "forbidden_shell_true"
    return True, "ok"


def _shadow_verify_generated_script(
    manifest: Any,
    script_source: str,
) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="fp_shadow_verify_") as tmp_dir:
        tmp_script = Path(tmp_dir) / (manifest.script_filename or "v1.py")
        tmp_script.write_text(script_source, encoding="utf-8")
        ok, reason = manifest.verify_integrity(tmp_script)
        if not ok:
            return False, f"integrity_failed: {reason}"
        try:
            code_obj = compile(script_source, str(tmp_script), "exec")
        except SyntaxError as exc:
            return False, f"compile_failed: {exc}"
        ns: dict[str, Any] = {"__name__": f"_shadow_{manifest.skill_id}"}
        try:
            exec(code_obj, ns)  # noqa: S102 - isolated shadow verification of AST-validated generated module
        except Exception as exc:
            return False, f"exec_failed: {type(exc).__name__}: {exc}"
        if ns.get("SKILL_ID") != manifest.skill_id:
            return False, f"skill_id_mismatch: {ns.get('SKILL_ID')!r} != {manifest.skill_id!r}"
        if not (callable(ns.get("run")) or callable(ns.get("main"))):
            return False, "missing_run_or_main_entrypoint"
    return True, "ok"


def _is_live_post_wave_input(row: Mapping[str, Any]) -> bool:
    # Older outcome logs predate provenance tags. Never relabel tagged
    # fixtures or simulated inputs as live work when emitting sleep receipts.
    return is_live_event({"provenance": "live_execution", **row})


def _stage1_trajectory_distillation(
    ops_path: Path,
    *,
    dry_run: bool,
    min_motif_occurrences: int,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    from fractalpus.smartscripts.compiler import (
        SmartScriptManifest,
        SmartScriptStep,
        generate_script_source,
        validate_step_safety,
    )
    from fractalpus.smartscripts.graduation import promote_active_version_cas
    from fractalpus.smartscripts.runtime import update_capability_index

    smartscripts_dir = ops_path / "smartscripts"
    candidate_wals = [
        ops_path / "trajectories.wal.jsonl",
        smartscripts_dir / "trajectories.wal.jsonl",
    ]
    wal_files_scanned: list[str] = []
    seen_wal_resolved: set[str] = set()

    trajectories_scanned = 0
    motif_groups: dict[str, dict[str, Any]] = {}

    for wal_path in candidate_wals:
        try:
            resolved = str(wal_path.resolve())
        except OSError:
            resolved = str(wal_path)
        if resolved in seen_wal_resolved:
            continue
        seen_wal_resolved.add(resolved)
        if not wal_path.is_file():
            continue
        wal_files_scanned.append(str(wal_path))
        for row in _iter_jsonl_safe(wal_path):
            trajectories_scanned += 1
            if not _is_live_post_wave_input(row) or _is_trajectory_failed(row):
                continue
            workflow_name, traj_id, steps = _extract_steps_from_wal_row(
                row, step_cls=SmartScriptStep
            )
            if not steps:
                continue
            canonical_sig = _canonical_json(
                {
                    "steps": [
                        {
                            "step_kind": s.step_kind,
                            "modality": s.modality,
                            "action": s.action,
                            "params": s.params,
                            "expected_exit_code": s.expected_exit_code,
                        }
                        for s in steps
                    ]
                }
            )
            sig_hash = hashlib.sha256(canonical_sig.encode("utf-8")).hexdigest()[:16]
            grp = motif_groups.get(sig_hash)
            if grp is None:
                motif_groups[sig_hash] = {
                    "sig_hash": sig_hash,
                    "workflow_name": workflow_name or f"motif-{sig_hash[:8]}",
                    "steps": steps,
                    "trajectory_ids": [traj_id] if traj_id else [],
                    "occurrences": 1,
                }
            else:
                grp["occurrences"] += 1
                if traj_id and traj_id not in grp["trajectory_ids"]:
                    grp["trajectory_ids"].append(traj_id)

    threshold = max(1, int(min_motif_occurrences))
    qualifying = [g for g in motif_groups.values() if g["occurrences"] >= threshold]
    qualifying.sort(key=lambda g: (-g["occurrences"], g["workflow_name"], g["sig_hash"]))

    compiled_skills: list[dict[str, Any]] = []
    rejected_motifs: list[dict[str, Any]] = []
    shadow_verified_count = 0
    activated_count = 0
    used_skill_ids: set[str] = set()

    for grp in qualifying:
        wf_name = str(grp["workflow_name"])
        steps = grp["steps"]
        safe_ok, safe_reason = _check_motif_steps_safety(
            steps, validate_step_safety_fn=validate_step_safety
        )
        if not safe_ok:
            rejected_motifs.append(
                {
                    "workflow_name": wf_name,
                    "occurrences": grp["occurrences"],
                    "reason": safe_reason,
                }
            )
            continue

        base_slug = _slugify(wf_name, max_len=40)
        skill_id = base_slug
        if skill_id in used_skill_ids:
            skill_id = f"{base_slug}-{grp['sig_hash'][:6]}"
        used_skill_ids.add(skill_id)

        skill_dir = smartscripts_dir / skill_id
        active_path = skill_dir / "active.json"
        previous = active_path.read_bytes() if active_path.is_file() else None
        parent = int(json.loads(previous)["active_version"]) if previous is not None else None
        version = max(_next_script_version(skill_dir), (parent or 0) + 1)
        script_path = skill_dir / f"v{version}.py"
        manifest_path = skill_dir / f"v{version}.manifest.json"
        manifest = SmartScriptManifest(
            skill_id=skill_id,
            workflow_name=wf_name,
            version=version,
            parent_version=parent,
            steps=steps,
            source_trajectory_ids=list(grp["trajectory_ids"]),
            provenance="live_execution",
            verified_run_count=int(grp["occurrences"]),
            enabled=True,
            compiled_at_utc=_utc_now_iso(),
            script_filename=script_path.name,
        )
        script_source = generate_script_source(manifest, store_dir=smartscripts_dir)
        ast_ok, ast_reason = _validate_post_wave_script_ast(script_source)
        if not ast_ok:
            rejected_motifs.append(
                {
                    "skill_id": skill_id,
                    "workflow_name": wf_name,
                    "occurrences": grp["occurrences"],
                    "reason": ast_reason,
                }
            )
            continue

        script_source_lf = script_source.replace("\r\n", "\n").replace("\r", "\n")
        manifest.script_sha256 = hashlib.sha256(script_source_lf.encode("utf-8")).hexdigest()
        manifest.manifest_sha256 = manifest.compute_sha256()

        shadow_ok, shadow_reason = _shadow_verify_generated_script(manifest, script_source_lf)
        if not shadow_ok:
            rejected_motifs.append(
                {
                    "skill_id": skill_id,
                    "workflow_name": wf_name,
                    "occurrences": grp["occurrences"],
                    "reason": f"shadow_verify_failed: {shadow_reason}",
                }
            )
            continue
        shadow_verified_count += 1

        activated = False

        if not dry_run:
            _publish_immutable_text(script_path, script_source_lf)
            _publish_immutable_text(
                manifest_path, json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n"
            )
            active_payload = {
                "schema_version": "1.0",
                "skill_id": skill_id,
                "active_version": version,
                "version": version,
                "enabled": True,
                "health_state": "healthy",
                "status": "active",
                "activated_utc": _utc_now_iso(),
                "manifest_sha256": manifest.manifest_sha256,
                "script_sha256": manifest.script_sha256,
            }
            promote_active_version_cas(skill_dir, previous, active_payload)
            activated = True
            activated_count += 1

        compiled_skills.append(
            {
                "skill_id": skill_id,
                "workflow_name": wf_name,
                "occurrences": int(grp["occurrences"]),
                "manifest_path": str(manifest_path),
                "script_path": str(script_path),
                "active_path": str(active_path),
                "sha256": manifest.script_sha256,
                "script_sha256": manifest.script_sha256,
                "manifest_sha256": manifest.manifest_sha256,
                "shadow_verified": True,
                "activated": activated,
            }
        )

    if not dry_run and activated_count > 0:
        update_capability_index(smartscripts_dir)

    elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "wal_files_scanned": wal_files_scanned,
        "trajectories_scanned": trajectories_scanned,
        "motifs_found": len(qualifying),
        "compiled_skills": compiled_skills,
        "shadow_verified_count": shadow_verified_count,
        "activated_count": activated_count,
        "rejected_motifs": rejected_motifs,
    }


def _extract_outcome_bool(row: Mapping[str, Any]) -> bool | None:
    for key in (
        "passed",
        "pass_at_1",
        "first_pass_ci",
        "verified_pass",
        "first_pass_merge",
        "ci_passed",
    ):
        val = row.get(key)
        if isinstance(val, bool):
            return val
    outcome = row.get("outcome")
    if isinstance(outcome, bool):
        return outcome
    if isinstance(outcome, str):
        low = outcome.strip().lower()
        if low in {"pass", "passed", "ok", "success", "succeeded", "merged"}:
            return True
        if low in {"fail", "failed", "error", "rejected"}:
            return False
    return None


def _extract_predicted_prob(row: Mapping[str, Any]) -> float | None:
    for key in ("predicted_pass_prob", "posterior_mean", "p_pred", "confidence"):
        val = row.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            fval = float(val)
            if 0.0 <= fval <= 1.0:
                return fval
    return None


def _stage2_routing_calibration(
    ops_path: Path,
    *,
    wave_id: str,
    dry_run: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    from fractalpus.routing.thompson_bandit import ContextualThompsonBandit

    bandit = ContextualThompsonBandit.from_ops_dir(ops_path)
    selection = bandit.recommend_calibrated_gear(
        level="worker",
        role="worker",
        complexity_bucket="medium",
        seed=42,
    )

    stats: dict[str, dict[str, Any]] = {
        g: {
            "alpha": 2.0,
            "beta": 1.0,
            "observations": 0,
            "brier_sum": 0.0,
            "cost_n": 0,
            "cost_mean": 0.0,
            "cost_m2": 0.0,
            "lat_n": 0,
            "lat_mean": 0.0,
            "lat_m2": 0.0,
        }
        for g in _POST_WAVE_GEARS
    }

    outcome_files = [
        ops_path / "routing_ledger.jsonl",
        ops_path / "tier_outcomes.jsonl",
        ops_path / "role_outcomes.jsonl",
        ops_path / "specialization" / "role_outcomes.jsonl",
    ]

    samples_ingested = 0
    total_brier_sum = 0.0

    for path in outcome_files:
        for row in _iter_jsonl_safe(path):
            if not _is_live_post_wave_input(row):
                continue
            raw_gear = row.get("gear") or row.get("selected_gear") or row.get("active_gear")
            gear = str(raw_gear or "").strip().lower()
            if gear not in stats:
                continue
            passed = _extract_outcome_bool(row)
            if passed is None:
                continue

            st = stats[gear]
            y = 1.0 if passed else 0.0
            p_pred = _extract_predicted_prob(row)
            if p_pred is None:
                p_pred = st["alpha"] / (st["alpha"] + st["beta"])
            sq_err = (p_pred - y) ** 2
            st["brier_sum"] += sq_err
            total_brier_sum += sq_err
            st["observations"] += 1
            samples_ingested += 1

            if passed:
                st["alpha"] += 1.0
            else:
                st["beta"] += 1.0

            raw_cost = row.get("cost_usd") or row.get("token_cost_usd") or row.get("actual_usd")
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                cval = float(raw_cost)
                st["cost_n"] += 1
                delta = cval - st["cost_mean"]
                st["cost_mean"] += delta / st["cost_n"]
                st["cost_m2"] += delta * (cval - st["cost_mean"])

            raw_lat = row.get("latency_s") or row.get("latency_sec") or row.get("wall_seconds")
            if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool):
                lval = float(raw_lat)
                st["lat_n"] += 1
                delta = lval - st["lat_mean"]
                st["lat_mean"] += delta / st["lat_n"]
                st["lat_m2"] += delta * (lval - st["lat_mean"])

    overall_brier_score = (
        round(total_brier_sum / samples_ingested, 6) if samples_ingested > 0 else None
    )
    per_gear_brier: dict[str, float | None] = {}
    gear_posteriors: dict[str, dict[str, Any]] = {}
    for g in _POST_WAVE_GEARS:
        st = stats[g]
        obs = st["observations"]
        per_gear_brier[g] = round(st["brier_sum"] / obs, 6) if obs > 0 else None
        gear_posteriors[g] = {
            "alpha": round(st["alpha"], 6),
            "beta": round(st["beta"], 6),
            "posterior_mean": round(st["alpha"] / (st["alpha"] + st["beta"]), 6),
            "observations": obs,
            "brier_score": per_gear_brier[g],
            "mean_cost_usd": round(st["cost_mean"], 6) if st["cost_n"] > 0 else None,
            "mean_latency_s": round(st["lat_mean"], 6) if st["lat_n"] > 0 else None,
        }

    posteriors_path = ops_path / "consolidation" / "routing_posteriors.json"
    written = False
    if not dry_run:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "wave_id": str(wave_id),
            "evaluated_utc": _utc_now_iso(),
            "samples_ingested": samples_ingested,
            "overall_brier_score": overall_brier_score,
            "per_gear_brier": per_gear_brier,
            "gear_posteriors": gear_posteriors,
            "recommended_gear": selection.selected_gear,
        }
        payload["receipt_sha256"] = _sha256_canonical(payload)
        _atomic_write_json(posteriors_path, payload)
        written = True

    elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "samples_ingested": samples_ingested,
        "overall_brier_score": overall_brier_score,
        "per_gear_brier": per_gear_brier,
        "gear_posteriors": gear_posteriors,
        "recommended_gear": selection.selected_gear,
        "posteriors_path": str(posteriors_path),
        "written": written,
    }


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                blocks.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                blocks.append(current)
            current = {
                "worktree": line[len("worktree ") :].strip(),
                "HEAD": "",
                "branch": "",
                "bare": False,
                "detached": False,
                "locked": False,
                "prunable": False,
            }
        elif line.startswith("HEAD "):
            current["HEAD"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip()
        elif line == "bare":
            current["bare"] = True
        elif line == "detached":
            current["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
    if current:
        blocks.append(current)
    return blocks


def _retired_wave_worktrees(shifts_dir: Path, wave_id: str) -> dict[tuple[Path, str], Path]:
    """Require a supervisor retirement stamp bound to this wave, path and branch."""
    if not wave_id.strip():
        return {}
    retired: dict[tuple[Path, str], Path] = {}
    protected_paths: set[Path] = set()
    protected_branches: set[str] = set()
    for card_path in shifts_dir.glob("*.json"):
        card = _read_json_safe(card_path)
        if not isinstance(card, dict) or card_path.is_symlink():
            return {}  # An unreadable binding may protect an active worktree.
        branch = str(card.get("branch") or "").removeprefix("refs/heads/")
        paths = [
            Path(value) for value in (card.get("worktree_path"), card.get("workspace_root"))
            if isinstance(value, str) and value.strip()
        ]
        if (
            card.get("retired") is True
            and card.get("active") is False
            and card.get("status") == "retired"
            and card.get("wave_id") == wave_id
            and branch and paths and paths[0].is_absolute()
        ):
            retired[paths[0].resolve(), branch] = card_path
        else:
            protected_paths.update((card_path.parent / path).resolve() for path in paths)
            protected_branches.add(branch)
    return {
        (path, branch): card for (path, branch), card in retired.items()
        if path not in protected_paths and branch not in protected_branches
    }


def _stage3_worktree_and_blood_prune(
    repo_path: Path,
    *,
    ops_path: Path,
    wave_id: str,
    dry_run: bool,
    blood_bin: Path | str | None,
    deadline: float,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    errors: list[str] = []
    pruned_worktrees: list[str] = []
    would_prune_worktrees: list[str] = []
    preserved_worktrees: list[dict[str, str]] = []
    worktrees_scanned = 0

    def _rem(cap: float = 15.0) -> float:
        return max(0.5, min(cap, deadline - time.monotonic()))

    repo_resolved = repo_path.resolve()
    list_proc = subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=_rem(10.0),
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if list_proc.returncode != 0:
        errors.append(f"git worktree list failed: {list_proc.stderr.strip()}")
        blocks: list[dict[str, Any]] = []
    else:
        blocks = _parse_worktree_porcelain(list_proc.stdout)

    shifts_dir = ops_path / "shifts"
    retired = _retired_wave_worktrees(shifts_dir, wave_id) if blocks else {}
    has_main_ref = False
    if retired and (deadline - time.monotonic()) > 0.0:
        main_ref_proc = subprocess.run(
            ["git", "-C", str(repo_path), "show-ref", "--verify", "--quiet", "refs/heads/main"],
            capture_output=True,
            text=True,
            timeout=_rem(5.0),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        has_main_ref = main_ref_proc.returncode == 0
        if main_ref_proc.returncode not in (0, 1):
            errors.append(f"git show-ref failed: {main_ref_proc.stderr.strip()}")
            retired.clear()

    for block in blocks:
        worktrees_scanned += 1
        wt_str = str(block.get("worktree") or "")
        wt_path = Path(wt_str)
        wt_resolved = wt_path.resolve()

        branch = str(block.get("branch") or "")
        if worktrees_scanned == 1 or wt_resolved == repo_resolved:
            preserved_worktrees.append({"path": wt_str, "reason": "main_repo_root"})
            continue
        if block.get("bare"):
            preserved_worktrees.append({"path": wt_str, "reason": "bare"})
            continue
        if block.get("locked"):
            preserved_worktrees.append({"path": wt_str, "reason": "locked"})
            continue
        if branch in {"refs/heads/main", "refs/heads/master"}:
            preserved_worktrees.append({"path": wt_str, "reason": "protected_branch"})
            continue
        if not wt_path.exists():
            preserved_worktrees.append({"path": wt_str, "reason": "missing_path"})
            continue
        binding = (wt_resolved, branch.removeprefix("refs/heads/"))
        if (
            wt_path.is_symlink()
            or not branch.startswith("refs/heads/")
            or binding not in retired
        ):
            preserved_worktrees.append({"path": wt_str, "reason": "not_retired_for_wave"})
            continue

        if (deadline - time.monotonic()) <= 0.0:
            preserved_worktrees.append({"path": wt_str, "reason": "budget_exhausted"})
            continue

        status_proc = subprocess.run(
            ["git", "-C", wt_str, "status", "--porcelain=v2", "--branch"],
            capture_output=True,
            text=True,
            timeout=_rem(10.0),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        status_lines = status_proc.stdout.splitlines()
        if status_proc.returncode != 0 or any(not line.startswith("# ") for line in status_lines):
            if status_proc.returncode != 0:
                errors.append(f"git status failed for {wt_str}: {status_proc.stderr.strip()}")
            preserved_worktrees.append({"path": wt_str, "reason": "dirty_or_status_failed"})
            continue

        wt_head = str(block.get("HEAD") or "").strip()
        if f"# branch.oid {wt_head}" not in status_lines or f"# branch.head {binding[1]}" not in status_lines:
            preserved_worktrees.append({"path": wt_str, "reason": "checkout_changed"})
            continue

        anc_head = subprocess.run(
            ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", wt_head, "HEAD"],
            capture_output=True,
            text=True,
            timeout=_rem(10.0),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        is_merged = anc_head.returncode == 0
        if anc_head.returncode not in (0, 1):
            errors.append(f"git merge-base failed for {wt_str}: {anc_head.stderr.strip()}")
        elif not is_merged and has_main_ref and (deadline - time.monotonic()) > 0.0:
            anc_main = subprocess.run(
                ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", wt_head, "refs/heads/main"],
                capture_output=True,
                text=True,
                timeout=_rem(10.0),
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            is_merged = anc_main.returncode == 0
            if anc_main.returncode not in (0, 1):
                errors.append(f"git merge-base failed for {wt_str}: {anc_main.stderr.strip()}")

        if not is_merged:
            preserved_worktrees.append({"path": wt_str, "reason": "unmerged_commits"})
            continue

        if dry_run:
            would_prune_worktrees.append(wt_str)
        else:
            from fractalpus.bus_io import file_lock

            # The supervisor may have reassigned or reactivated the checkout
            # during the Git checks. Recheck under the supervisor's card lock.
            card = retired[binding]
            with file_lock(card, timeout_s=_rem(), stale_s=60.0):
                if _retired_wave_worktrees(shifts_dir, wave_id).get(binding) != card:
                    preserved_worktrees.append({"path": wt_str, "reason": "ownership_changed"})
                    continue
                rm_proc = subprocess.run(
                    ["git", "-C", str(repo_path), "worktree", "remove", wt_str],
                    capture_output=True,
                    text=True,
                    timeout=_rem(15.0),
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
            if rm_proc.returncode == 0:
                pruned_worktrees.append(wt_str)
            else:
                errors.append(f"worktree remove failed for {wt_str}: {rm_proc.stderr.strip()}")
                preserved_worktrees.append({"path": wt_str, "reason": "remove_failed"})

    # Never run repository-wide 'worktree prune' on unrelated registrations.
    git_prune_ok = not dry_run and not errors

    # Resolve blood binary
    resolved_blood: Path | None = None
    if blood_bin is not None:
        bp = Path(blood_bin)
        if bp.is_file():
            resolved_blood = bp
    else:
        env_blood = os.environ.get("FRACTALPUS_BLOOD_BIN")
        if env_blood and Path(env_blood).is_file():
            resolved_blood = Path(env_blood)
        else:
            which_blood = shutil.which("blood")
            if which_blood and Path(which_blood).is_file():
                resolved_blood = Path(which_blood)

    if errors:
        blood_cache_prune: dict[str, Any] = {"skipped": True, "reason": "git_error"}
    elif resolved_blood is None:
        blood_cache_prune = {"blood_present": False, "skipped": True}
    elif dry_run:
        blood_cache_prune = {
            "blood_present": True,
            "blood_bin": str(resolved_blood),
            "dry_run": True,
            "skipped": True,
        }
    elif (deadline - time.monotonic()) <= 0.0:
        blood_cache_prune = {
            "blood_present": True,
            "blood_bin": str(resolved_blood),
            "skipped": True,
            "reason": "budget_exhausted",
        }
    else:
        bproc = subprocess.run(
            [str(resolved_blood), "cache", "prune"],
            capture_output=True,
            text=True,
            timeout=_rem(15.0),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        blood_cache_prune = {
            "blood_present": True,
            "blood_bin": str(resolved_blood),
            "returncode": int(bproc.returncode),
            "stdout": bproc.stdout,
            "stderr": bproc.stderr,
            "ok": bproc.returncode == 0,
        }
        if bproc.returncode != 0:
            errors.append(f"blood cache prune failed: {bproc.stderr.strip()}")

    elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "error" if errors else "ok",
        "elapsed_ms": elapsed_ms,
        "worktrees_scanned": worktrees_scanned,
        "pruned_worktrees": pruned_worktrees,
        "would_prune_worktrees": would_prune_worktrees,
        "preserved_worktrees": preserved_worktrees,
        "git_prune_ok": git_prune_ok,
        "blood_cache_prune": blood_cache_prune,
        "errors": errors,
    }


def _convert_paired_observations(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        converted: dict[str, list[tuple[float, float]]] = {}
        for axis, pairs in raw.items():
            if not isinstance(pairs, Sequence):
                continue
            converted[str(axis)] = [
                (float(pair[0]), float(pair[1]))
                for pair in pairs
                if isinstance(pair, Sequence) and len(pair) >= 2
            ]
        return converted
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        out: list[tuple[dict[str, float], dict[str, float]]] = []
        for item in raw:
            if isinstance(item, Sequence) and len(item) >= 2:
                b, c = item[0], item[1]
                if isinstance(b, Mapping) and isinstance(c, Mapping):
                    out.append(
                        (
                            {str(k): float(v) for k, v in b.items()},
                            {str(k): float(v) for k, v in c.items()},
                        )
                    )
        return out
    return None


def _stage4_evolution_firewall(
    ops_path: Path,
    *,
    dry_run: bool,
    evalue_min_promote: float,
    candidates: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    from fractalpus.arena_v2.eval_firewall import (
        EvalFirewall,
        EvalFirewallConfig,
        MutantCandidate,
    )
    from fractalpus.arena_v2.signed_leaderboard import ReleaseMetrics

    min_evalue = max(20.0, float(evalue_min_promote))
    discovered: list[dict[str, Any]] = []

    cand_dir = ops_path / "evolution" / "candidates"
    if cand_dir.is_dir():
        for cand_file in sorted(cand_dir.glob("*.json"), key=lambda p: p.name):
            parsed = _read_json_safe(cand_file)
            if isinstance(parsed, dict) and _is_live_post_wave_input(parsed):
                discovered.append(parsed)
    if candidates:
        for item in candidates:
            if isinstance(item, Mapping) and _is_live_post_wave_input(item):
                discovered.append(dict(item))

    verdicts: list[dict[str, Any]] = []
    promoted_count = 0
    rejected_count = 0

    def _run_with_paths(neg_path: Path, lb_path: Path) -> None:
        nonlocal promoted_count, rejected_count
        for idx, cand in enumerate(discovered):
            require_holdout = bool(cand.get("prev_holdouts") and cand.get("new_holdouts"))
            cfg = EvalFirewallConfig(
                negative_ledger_path=neg_path,
                leaderboard_path=lb_path,
                evalue_min_promote=min_evalue,
                require_holdout_novelty=require_holdout,
            )
            firewall = EvalFirewall(cfg)
            raw_rm = cand.get("release_metrics")
            release_metrics = None
            if isinstance(raw_rm, Mapping):
                release_metrics = ReleaseMetrics(**dict(raw_rm))
            mutant = MutantCandidate(
                mutant_id=str(cand.get("mutant_id") or f"candidate-{idx}"),
                proposal_id=str(cand.get("proposal_id") or f"proposal-{idx}"),
                target_path=str(cand.get("target_path") or "fractalpus/unknown.py"),
                before_source=cand.get("before_source"),
                after_source=str(cand.get("after_source") or ""),
                diff_text=str(cand.get("diff_text") or ""),
                release_tag=str(cand.get("release_tag") or "post-wave"),
                commit_sha=str(cand.get("commit_sha") or ""),
                risk_tier=str(cand.get("risk_tier") or "core_bus_hooks_security"),
                metadata=dict(cand.get("metadata") or {}),
                paired_observations=_convert_paired_observations(cand.get("paired_observations")),
                prev_holdouts=cand.get("prev_holdouts"),
                new_holdouts=cand.get("new_holdouts"),
                release_metrics=release_metrics,
                nonconformity_score=cand.get("nonconformity_score"),
                jev_status=str(cand.get("jev_status") or "ok"),
                run_pbt=bool(cand.get("run_pbt", False)),
                holdout_count=int(cand.get("holdout_count", 0)),
            )
            verdict = firewall.evaluate(mutant)
            vdict = verdict.to_dict()
            if verdict.verdict == "PROMOTE" and (
                verdict.e_value is None or float(verdict.e_value) < min_evalue
            ):
                entry_sha = firewall.negative_ledger.append_rejection(
                    {
                        "mutant_id": mutant.mutant_id,
                        "proposal_id": mutant.proposal_id,
                        "patch_sha256": verdict.patch_sha256,
                        "target_path": mutant.target_path,
                        "violation_type": "evalue-not-promoted",
                        "reason": (
                            f"Fail-closed e-value gate: e_value={verdict.e_value!r} "
                            f"< min_evalue={min_evalue}"
                        ),
                        "shrunk_counterexample": verdict.shrunk_counterexample,
                        "evidence": dict(verdict.evidence),
                        "e_value": verdict.e_value,
                        "e_value_trajectory": verdict.e_value_trajectory,
                    }
                )
                vdict["verdict"] = "REJECT"
                vdict["violation_type"] = "evalue-not-promoted"
                vdict["reason"] = (
                    f"Fail-closed e-value gate: e_value={verdict.e_value!r} "
                    f"< min_evalue={min_evalue}"
                )
                vdict["negative_ledger_entry_sha256"] = entry_sha
                vdict["leaderboard_entry_hash"] = None

            if vdict["verdict"] == "PROMOTE":
                promoted_count += 1
            else:
                rejected_count += 1
            verdicts.append(vdict)

    if dry_run:
        with tempfile.TemporaryDirectory(prefix="fp_eval_fw_dry_") as tmp_dir:
            neg_ledger_path = Path(tmp_dir) / "negative_ledger.jsonl"
            leaderboard_path = Path(tmp_dir) / "pareto_leaderboard.jsonl"
            _run_with_paths(neg_ledger_path, leaderboard_path)
    else:
        evo_dir = ops_path / "evolution"
        neg_ledger_path = evo_dir / "negative_ledger.jsonl"
        leaderboard_path = evo_dir / "pareto_leaderboard.jsonl"
        _run_with_paths(neg_ledger_path, leaderboard_path)

    elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "evalue_min_promote": min_evalue,
        "candidates_discovered": len(discovered),
        "evaluated_count": len(verdicts),
        "promoted_count": promoted_count,
        "rejected_count": rejected_count,
        "negative_ledger_path": str(neg_ledger_path),
        "leaderboard_path": str(leaderboard_path),
        "verdicts": verdicts,
    }


def _extract_real_wave_id(row: Mapping[str, Any]) -> str:
    """Return an explicit non-empty ``wave_id``; never fabricate from ``execution_id``."""
    for container in (row, row.get("detail"), row.get("provenance")):
        if not isinstance(container, Mapping):
            continue
        raw = container.get("wave_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _row_has_verified_positive_signal(row: Mapping[str, Any]) -> bool:
    """Require real positive signal (measured benefit, savings, or catches) for effective credit."""
    if observed_savings(row):
        return True
    for container in (row, row.get("detail")):
        if not isinstance(container, Mapping):
            continue
        mb = container.get("measured_benefit")
        if isinstance(mb, (int, float)) and not isinstance(mb, bool) and mb > 0:
            return True
        if isinstance(mb, Mapping) and any(
            isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
            for v in mb.values()
        ):
            return True
        vc = container.get("violations_caught")
        if isinstance(vc, (int, float)) and not isinstance(vc, bool) and vc > 0:
            return True
        if container.get("blocked") is True:
            return True
    return False


def compute_wave_tagged_autophagy_candidates(
    ops_dir: Path | str,
    *,
    min_waves: int = 2,
) -> dict[str, Any]:
    """Compute 2-wave autophagy candidates STRICTLY from real ``wave_id``-tagged live rows.

    Enforces P0 quarantine: refuses to prune or flag any organ when fewer than
    ``min_waves`` distinct genuinely ``wave_id``-tagged waves exist, ignores
    untagged/fake-effective historical rows, quarantines malformed numeric rows,
    and orders waves chronologically across both history and ledger sources.
    """
    ops_path = Path(ops_dir)
    threshold = max(2, int(min_waves))
    seen_index: dict[str, int] = {}
    wave_first_ts: dict[str, float] = {}
    # organ_id -> {wave_id: [invoked, effective]}
    per_organ: dict[str, dict[str, list[int]]] = {}
    untagged_ignored = 0
    malformed_rows_quarantined = 0

    def _parse_row_ts(row: dict[str, Any]) -> float | None:
        for key in ("timestamp_utc", "ts_utc", "recorded_at", "evaluated_utc", "timestamp", "ts"):
            raw = row.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)):
                return float(raw)
            if isinstance(raw, str):
                text = raw.strip()
                if not text:
                    continue
                try:
                    return float(text)
                except ValueError:
                    pass
                try:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.timestamp()
                except ValueError:
                    continue
        return None

    def _safe_nonneg_int(val: Any) -> int | None:
        if val is None:
            return 0
        if isinstance(val, bool):
            return 0
        if isinstance(val, int):
            return max(0, val)
        if isinstance(val, float):
            return max(0, int(val))
        if isinstance(val, str):
            text = val.strip()
            if not text:
                return 0
            try:
                return max(0, int(text))
            except ValueError:
                return None
        return None

    def _natural_wave_key(wid: str) -> tuple[tuple[int, int | str], ...]:
        tokens: list[tuple[int, int | str]] = []
        for part in re.split(r"(\d+)", wid.lower()):
            if not part:
                continue
            if part.isdigit():
                tokens.append((0, int(part)))
            else:
                tokens.append((1, part))
        return tuple(tokens)

    def _record_wave_id(wid: str, row_ts: float | None) -> None:
        if wid not in seen_index:
            seen_index[wid] = len(seen_index)
        if row_ts is not None:
            prev = wave_first_ts.get(wid)
            if prev is None or row_ts < prev:
                wave_first_ts[wid] = row_ts

    history_path = ops_path / "consolidation" / "organ_effectiveness_history.jsonl"
    for row in _iter_jsonl_safe(history_path):
        if not isinstance(row, dict) or not _is_live_post_wave_input(row):
            continue
        wid = _extract_real_wave_id(row)
        if not wid:
            untagged_ignored += 1
            continue
        oid = str(row.get("organ_id") or row.get("capability_id") or row.get("id") or "").strip()
        if not oid:
            continue
        inv = _safe_nonneg_int(row.get("invoked"))
        raw_eff = _safe_nonneg_int(row.get("effective"))
        if inv is None or raw_eff is None:
            malformed_rows_quarantined += 1
            continue
        _record_wave_id(wid, _parse_row_ts(row))
        eff = raw_eff if (raw_eff > 0 and ("measured_benefit" not in row or _row_has_verified_positive_signal(row))) else 0
        bucket = per_organ.setdefault(oid, {}).setdefault(wid, [0, 0])
        bucket[0] += inv
        bucket[1] += eff

    ledger_path = ops_path / "capability_ledger.jsonl"
    for row in _iter_jsonl_safe(ledger_path):
        if not isinstance(row, dict):
            continue
        state = str(row.get("state") or row.get("stage") or "").strip().lower()
        if state == "discovered":
            continue
        prov = row.get("provenance")
        if prov is not None and not is_live_event(row):
            continue
        if not _is_live_post_wave_input(row):
            continue
        wid = _extract_real_wave_id(row)
        if not wid:
            untagged_ignored += 1
            continue
        oid = str(row.get("organ_id") or row.get("capability_id") or row.get("id") or "").strip().removeprefix("organ:").strip()
        if not oid:
            continue
        _record_wave_id(wid, _parse_row_ts(row))
        inv_delta = 1 if state == "invoked" else 0
        eff_delta = 1 if (state == "effective" and _row_has_verified_positive_signal(row)) else 0
        bucket = per_organ.setdefault(oid, {}).setdefault(wid, [0, 0])
        bucket[0] += inv_delta
        bucket[1] += eff_delta

    all_waves = list(seen_index.keys())
    if all_waves and all(w in wave_first_ts for w in all_waves):
        wave_order = sorted(
            all_waves,
            key=lambda w: (wave_first_ts[w], _natural_wave_key(w), seen_index[w]),
        )
    elif all_waves and all(any(ch.isdigit() for ch in w) for w in all_waves):
        wave_order = sorted(
            all_waves,
            key=lambda w: (_natural_wave_key(w), wave_first_ts.get(w, float("inf")), seen_index[w]),
        )
    else:
        wave_order = sorted(
            all_waves,
            key=lambda w: (wave_first_ts.get(w, float("inf")), _natural_wave_key(w), seen_index[w]),
        )

    if len(wave_order) < threshold:
        return {
            "quarantined": True,
            "quarantine_reason": f"insufficient_wave_tagged_history:{len(wave_order)}<{threshold}",
            "min_waves_required": threshold,
            "tagged_waves_count": len(wave_order),
            "tagged_waves": wave_order,
            "untagged_rows_ignored": untagged_ignored,
            "malformed_rows_quarantined": malformed_rows_quarantined,
            "candidates": [],
            "compost_ids": [],
        }

    candidates: list[dict[str, Any]] = []
    for oid in sorted(per_organ):
        organ_waves = [w for w in wave_order if w in per_organ[oid]]
        trailing_zero = 0
        for wid in reversed(organ_waves):
            _inv, eff = per_organ[oid][wid]
            if eff > 0:
                break
            trailing_zero += 1
        if trailing_zero >= threshold:
            candidates.append(
                {
                    "organ_id": oid,
                    "consecutive_zero_effective_waves": trailing_zero,
                    "min_waves_required": threshold,
                    "waves_observed": organ_waves,
                    "total_invoked": sum(per_organ[oid][w][0] for w in organ_waves),
                    "total_effective": sum(per_organ[oid][w][1] for w in organ_waves),
                    "recommended_action": "borax_compost",
                    "reason": f"effective_zero_for_{trailing_zero}_real_tagged_waves",
                }
            )

    return {
        "quarantined": False,
        "quarantine_reason": None,
        "min_waves_required": threshold,
        "tagged_waves_count": len(wave_order),
        "tagged_waves": wave_order,
        "untagged_rows_ignored": untagged_ignored,
        "malformed_rows_quarantined": malformed_rows_quarantined,
        "candidates": candidates,
        "compost_ids": [c["organ_id"] for c in candidates],
    }


def _emit_post_wave_scorecard(
    repo_path: Path,
    ops_path: Path,
    *,
    wave_id: str,
    persist: bool,
) -> dict[str, Any]:
    """Emit ``.ops/rsi/wave_scorecard.jsonl`` when ``wave_scorecard.py`` is available (fail-open)."""
    try:
        from fractalpus.rsi import wave_scorecard as ws_mod
    except ImportError:
        return {"status": "unavailable", "written": False}
    try:
        if persist:
            scorecard, hist_path, latest_path = ws_mod.record_wave_scorecard(
                repo_path, wave_id=wave_id, ops_dir=ops_path, emit_ledger=False
            )
            return {
                "status": "ok",
                "written": True,
                "history_path": str(hist_path),
                "latest_path": str(latest_path),
                "scorecard": scorecard,
            }
        scorecard = ws_mod.compute_wave_scorecard(repo_path, wave_id=wave_id, ops_dir=ops_path)
        return {"status": "ok", "written": False, "scorecard": scorecard}
    except Exception as exc:
        return {"status": "error", "written": False, "error": f"{type(exc).__name__}: {exc}"}


def _stamp_octopus_cycle_ledger_elapsed_ms(
    repo_path: Path,
    *,
    execution_id: str,
    elapsed_ms: float,
    wave_id: str | None = None,
) -> None:
    """Backfill positive wall-clock ``elapsed_ms`` on rows emitted by *execution_id*.

    ``octopus_brain.ledger.record_organ_result`` omits ``detail.elapsed_ms``; stamping
    the measured cycle wall-clock duration on rows belonging to this exact ``execution_id``
    keeps ``.ops/capability_ledger.jsonl`` compliant with post-wave ``close-wave``
    invariants without mutating unrelated historical rows.
    """
    ledger_path = repo_path / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return
    try:
        raw_lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    changed = False
    updated_lines: list[str] = []
    safe_elapsed = max(0.001, round(float(elapsed_ms), 3))
    clean_wave = str(wave_id or "").strip()
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            updated_lines.append(line)
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            updated_lines.append(line)
            continue
        if isinstance(row, dict) and row.get("execution_id") == execution_id:
            detail = row.get("detail")
            if not isinstance(detail, dict):
                detail = {}
                row["detail"] = detail
            raw_el = detail.get("elapsed_ms")
            needs_el = True
            if isinstance(raw_el, (int, float)) and not isinstance(raw_el, bool) and float(raw_el) > 0.0:
                needs_el = False
            if needs_el:
                detail["elapsed_ms"] = safe_elapsed
                changed = True
            if clean_wave and not str(row.get("wave_id") or "").strip():
                row["wave_id"] = clean_wave
                if not str(detail.get("wave_id") or "").strip():
                    detail["wave_id"] = clean_wave
                changed = True
            updated_lines.append(json.dumps(row, sort_keys=True))
        else:
            updated_lines.append(line)
    if not changed:
        return
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=ledger_path.parent,
            prefix=f".{ledger_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_name = fh.name
            fh.write("\n".join(updated_lines) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, ledger_path)
    except OSError:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _run_bounded_octopus_cycle(
    repo_path: Path,
    *,
    timeout_s: float,
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Run ``octopus_brain.cycle.run_self_tooling_cycle()`` bounded & fail-open."""
    try:
        from fractalpus.octopus_brain.cycle import run_self_tooling_cycle
    except ImportError:
        return {"status": "unavailable", "ran": False}

    box: dict[str, Any] = {}
    done = threading.Event()
    exec_id = f"sleep-{uuid.uuid4().hex[:12]}"
    call_kwargs: dict[str, Any] = {"min_observation_waves": 2}
    try:
        params = inspect.signature(run_self_tooling_cycle).parameters
        if "execution_id" in params:
            call_kwargs["execution_id"] = exec_id
        if wave_id and "wave_id" in params:
            call_kwargs["wave_id"] = str(wave_id)
    except (TypeError, ValueError):
        pass
    t0 = time.perf_counter()

    def _target() -> None:
        try:
            box["report"] = run_self_tooling_cycle(repo_path, **call_kwargs)
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            done.set()

    worker = threading.Thread(target=_target, name="sleep-octopus-cycle", daemon=True)
    worker.start()
    finished = done.wait(timeout=max(0.1, float(timeout_s)))
    elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 2))
    if finished:
        _stamp_octopus_cycle_ledger_elapsed_ms(
            repo_path,
            execution_id=exec_id,
            elapsed_ms=elapsed_ms,
            wave_id=wave_id,
        )
    if not finished:
        return {
            "status": "timeout",
            "ran": True,
            "elapsed_ms": elapsed_ms,
            "timeout_s": round(float(timeout_s), 2),
        }
    if "error" in box:
        return {"status": "error", "ran": True, "elapsed_ms": elapsed_ms, "error": box["error"]}
    report = box.get("report")
    return {
        "status": "ok",
        "ran": True,
        "elapsed_ms": elapsed_ms,
        "execution_id": report.get("execution_id") if isinstance(report, Mapping) else exec_id,
        "promoted_count": len(report.get("promoted") or []) if isinstance(report, Mapping) else 0,
    }


def run_post_wave_consolidation(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
    wave_id: str = "wave",
    budget_seconds: float = 55.0,
    dry_run: bool = False,
    blood_bin: Path | str | None = None,
    min_motif_occurrences: int = 2,
    evalue_min_promote: float = 20.0,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    enable_octopus_cycle: bool = True,
) -> dict[str, Any]:
    """Run the 4-stage post-wave sleep consolidation pipeline under a strict <60s budget."""
    repo_path = Path(repo_root)
    ops_path = Path(ops_dir) if ops_dir is not None else (repo_path / ".ops")
    effective_budget = max(0.05, min(59.0, float(budget_seconds)))
    t0 = time.perf_counter()
    deadline = time.monotonic() + effective_budget
    budget_exhausted = False

    # Validate before creating any output. Otherwise a write to the default
    # ops path can create a missing repo and Git may discover its parent.
    repo_error = None
    remaining = deadline - time.monotonic()
    if remaining > 0:
        try:
            root = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(10.0, remaining),
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if root.returncode:
                repo_error = f"git rev-parse failed: {root.stderr.strip()}"
            elif Path(root.stdout.rstrip("\r\n")).resolve() != repo_path.resolve():
                repo_error = f"Not a Git worktree root: {repo_path}"
        except (OSError, subprocess.SubprocessError) as exc:
            repo_error = f"git rev-parse failed: {exc}"

    def _run_stage(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        nonlocal budget_exhausted
        if repo_error:
            return {"status": "error", "skipped": True, "error": repo_error, "elapsed_ms": 0.0}
        if (deadline - time.monotonic()) <= 0.0:
            budget_exhausted = True
            return {"status": "budget_exhausted", "skipped": True, "elapsed_ms": 0.0}
        st_t0 = time.perf_counter()
        try:
            return fn()
        except Exception as exc:
            return {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": max(0.001, round((time.perf_counter() - st_t0) * 1000.0, 3)),
            }

    stage1 = _run_stage(
        lambda: _stage1_trajectory_distillation(
            ops_path,
            dry_run=dry_run,
            min_motif_occurrences=min_motif_occurrences,
        )
    )
    stage2 = _run_stage(
        lambda: _stage2_routing_calibration(
            ops_path,
            wave_id=wave_id,
            dry_run=dry_run,
        )
    )
    stage3 = _run_stage(
        lambda: _stage3_worktree_and_blood_prune(
            repo_path,
            ops_path=ops_path,
            wave_id=wave_id,
            dry_run=dry_run,
            blood_bin=blood_bin,
            deadline=deadline,
        )
    )
    stage4 = _run_stage(
        lambda: _stage4_evolution_firewall(
            ops_path,
            dry_run=dry_run,
            evalue_min_promote=evalue_min_promote,
            candidates=candidates,
        )
    )

    wall_clock_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
    stages = {
        "trajectory_distillation": stage1,
        "routing_calibration": stage2,
        "worktree_and_blood_prune": stage3,
        "evolution_firewall": stage4,
    }

    budget_exhausted = budget_exhausted or time.monotonic() >= deadline
    all_stages_ok = not budget_exhausted and all(s.get("status") == "ok" for s in stages.values())
    if repo_error:
        top_status = "error"
    elif budget_exhausted:
        top_status = "budget_exhausted"
    else:
        top_status = "ok" if all_stages_ok else "partial_error"

    persist = not dry_run and not repo_error and remaining > 0
    if persist:
        from fractalpus.smartscripts.recorder import emit_capability_ledger_event

        ledger_path = ops_path / "capability_ledger.jsonl"
        history_path = ops_path / "consolidation" / "organ_effectiveness_history.jsonl"
        ts_utc = _utc_now_iso()

        # Count the actual output of each stage. Runtime measures cost, and
        # scanning inputs or writing an empty posterior is not a benefit.
        outcomes = {
            "trajectory_distillation": {"skills_activated": stage1.get("activated_count", 0)},
            "routing_calibration": {
                "samples_ingested": stage2.get("samples_ingested", 0) if stage2.get("written") else 0,
            },
            "worktree_and_blood_prune": {"worktrees_pruned": len(stage3.get("pruned_worktrees", []))},
            "evolution_firewall": {"candidates_evaluated": stage4.get("evaluated_count", 0)},
        }
        outcomes["sleep_engine"] = {
            key: count for result in outcomes.values() for key, count in result.items() if count > 0
        }
        engine = {"status": top_status, "elapsed_ms": wall_clock_ms}
        for organ_id, stage in {"sleep_engine": engine, **stages}.items():
            if stage.get("skipped"):
                continue
            detail = {
                "wave_id": str(wave_id),
                "elapsed_ms": stage["elapsed_ms"],
                "status": stage["status"],
            }
            emit_capability_ledger_event(
                ledger_path,
                capability_id=organ_id,
                state="invoked",
                kind="organ",
                detail=detail,
            )
            effective = all_stages_ok and any(n > 0 for n in outcomes[organ_id].values())
            benefit = outcomes[organ_id] if effective else {}
            if effective:
                emit_capability_ledger_event(
                    ledger_path,
                    capability_id=organ_id,
                    state="effective",
                    kind="organ",
                    detail={**detail, "measured_benefit": benefit},
                )
            _append_jsonl_line(
                history_path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "wave_id": str(wave_id),
                    "timestamp_utc": ts_utc,
                    "organ_id": organ_id,
                    "invoked": 1,
                    "effective": 1 if effective else 0,
                    "measured_benefit": benefit,
                    "verdict": "EFFECTIVE" if effective else "INEFFECTIVE_SHELFWARE",
                },
            )

    wave_scorecard_receipt: dict[str, Any] = {"status": "skipped", "written": False}
    octopus_cycle_receipt: dict[str, Any] = {"status": "skipped", "ran": False}
    if not repo_error and (deadline - time.monotonic()) > 0.0:
        wave_scorecard_receipt = _emit_post_wave_scorecard(
            repo_path, ops_path, wave_id=str(wave_id), persist=persist
        )
        rem_octo = deadline - time.monotonic()
        if persist and enable_octopus_cycle and rem_octo > 0.5:
            if ops_path.resolve() == (repo_path / ".ops").resolve():
                octopus_cycle_receipt = _run_bounded_octopus_cycle(
                    repo_path, timeout_s=min(10.0, rem_octo), wave_id=str(wave_id)
                )
            else:
                octopus_cycle_receipt = {
                    "status": "skipped_custom_ops_dir",
                    "ran": False,
                }
        elif dry_run:
            octopus_cycle_receipt = {"status": "skipped_dry_run", "ran": False}

    if repo_error:
        wave_autophagy: dict[str, Any] = {
            "quarantined": True,
            "quarantine_reason": "repo_error",
            "candidates": [],
            "compost_ids": [],
        }
    else:
        try:
            wave_autophagy = compute_wave_tagged_autophagy_candidates(ops_path, min_waves=2)
        except Exception as exc:  # noqa: BLE001
            wave_autophagy = {
                "quarantined": True,
                "quarantine_reason": f"wave_autophagy_error:{type(exc).__name__}:{exc}",
                "candidates": [],
                "compost_ids": [],
            }

    post_wave_semantic_digest = canonical_semantic_state_digest(
        {
            "wave_id": str(wave_id),
            "status": top_status,
            "all_stages_ok": all_stages_ok,
            "skills_activated": stage1.get("activated_count", 0),
            "samples_ingested": stage2.get("samples_ingested", 0),
            "candidates_evaluated": stage4.get("evaluated_count", 0),
        }
    )
    post_wave_intervention_credit = score_intervention_outcome(
        predicted_risk=0.8 if (not dry_run and stage4.get("evaluated_count", 0) > 0) else 0.1,
        intervention_taken=bool(not dry_run and stage4.get("evaluated_count", 0) > 0),
        final_outcome="ok" if all_stages_ok else "failed",
    )
    post_wave_scoreboard = (
        f"LEGIBLE_NET_POST_WAVE | wave={wave_id} | digest={post_wave_semantic_digest[:12]} | "
        f"status={top_status} | ss31={post_wave_intervention_credit['credit_class']}"
    )

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": top_status,
        "wave_id": str(wave_id),
        "evaluated_utc": _utc_now_iso(),
        "dry_run": bool(dry_run),
        "budget_seconds": effective_budget,
        "budget_exhausted": bool(budget_exhausted),
        "wall_clock_ms": wall_clock_ms,
        "repo_root": str(repo_path),
        "ops_dir": str(ops_path),
        "stages": stages,
        "all_stages_ok": all_stages_ok,
        "wave_scorecard": wave_scorecard_receipt,
        "octopus_brain_cycle": octopus_cycle_receipt,
        "wave_autophagy": wave_autophagy,
        "semantic_state_digest": post_wave_semantic_digest,
        "intervention_credit": post_wave_intervention_credit,
        "legible_scoreboard_line": post_wave_scoreboard,
    }
    if repo_error:
        receipt["error"] = repo_error
    receipt["receipt_sha256"] = _sha256_canonical(receipt)

    if persist:
        safe_wave = _slugify(str(wave_id), max_len=48)
        receipt_path = ops_path / "consolidation" / f"post_wave_{safe_wave}_receipt.json"
        _atomic_write_json(receipt_path, receipt)
        _append_jsonl_line(
            ops_path / "consolidation" / "post_wave_receipts.jsonl",
            {
                "schema_version": SCHEMA_VERSION,
                "wave_id": str(wave_id),
                "evaluated_utc": receipt["evaluated_utc"],
                "wall_clock_ms": wall_clock_ms,
                "budget_exhausted": bool(budget_exhausted),
                "all_stages_ok": receipt["all_stages_ok"],
                "receipt_sha256": receipt["receipt_sha256"],
                "receipt_path": str(receipt_path),
            },
        )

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
