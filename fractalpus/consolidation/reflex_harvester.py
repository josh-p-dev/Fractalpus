"""Sleep-consolidation reflex harvester: graveyard antibodies and trace SmartScripts.

Pure Python 3.10+ stdlib implementation (plus sibling ``fractalpus.smartscripts``
interfaces) providing:

- ``harvest_graveyard_antibodies``: fail-closed ``NC-RSI-1`` scar harvesting from
  runtime friction logs, RSI deopt bailout events, optional receipt files, bug
  issue payloads, and optional closed GitHub ``type:bug`` issues.
- ``compile_traces_to_smartscripts``: O(N) streaming motif compiler transforming
  v1.0/v2.0 ``cognitive_traces.jsonl`` sessions into SHA-256-sealed, LF-normalized,
  2x-shadow-parity-verified SmartScript packages.
- ``run_reflex_harvest``: combined orchestration returning a JSON-serializable report.

Implementation cells live under ``fractalpus.consolidation.reflex_cells``.
"""

# ruff: noqa: F401

from __future__ import annotations

import json
import os
import pprint
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fractalpus.consolidation.reflex_cells import (
    graveyard as _graveyard_cell,
)
from fractalpus.consolidation.reflex_cells import (
    trace_compiler as _trace_compiler_cell,
)
from fractalpus.consolidation.reflex_cells.constants import (
    _BUILTIN_FLEET_SKILL_IDS,
    _CANONICAL_WORKFLOWS,
    _CMD_TEXT_RE,
    _EXIT_CODE_TEXT_RE,
    _FILE_LINE_RE,
    _FORBIDDEN_AST_CALLS,
    _FORBIDDEN_AST_IMPORTS,
    _FORBIDDEN_STEP_PATTERNS,
    _GRAVEYARD_SCHEMA_VERSION,
    _INACTIVE_SCAR_STATES,
    _INLINE_SHA256_ANY_RE,
    _INLINE_SHA256_RE,
    _MAX_ACTIVE_SCARS,
    _MAX_ADVICE_CHARS,
    _MAX_MOTIF_LEN,
    _MIN_MOTIF_LEN,
    _NON_STOPWORDS,
    _SESSION_GAP_SECONDS,
    _SHA256_HEX_RE,
    _SHADOW_TIMEOUT_S,
    _SLUG_RE,
    _TOKEN_SPLIT_RE,
    _TRIVIAL_NOOP_COMMANDS,
    _UNHEALTHY_SCRIPT_STATES,
    _VALID_SEVERITIES,
    _VALID_SOURCES,
    DEFAULT_SCAR_TTL_DAYS,
    DEFAULT_SCAR_TTL_WAVES,
    PROVENANCE_DRY_RUN_PREVIEW,
    PROVENANCE_LIVE,
    PROVENANCE_SHADOW_DRY_RUN,
    SCHEMA_VERSION,
)
from fractalpus.consolidation.reflex_cells.io_utils import (
    _atomic_write_json,
    _atomic_write_text_lf,
    _cross_process_lock,
    _fcntl,
    _load_jsonl_records,
    _msvcrt,
    _resolve_existing_file,
)
from fractalpus.consolidation.reflex_cells.models import (
    CompiledSmartScriptCandidate,
    GraveyardHarvestReport,
    HarvestedScar,
    TraceCompilerReport,
)
from fractalpus.smartscripts._primitives import InputParamSpec, SkillCondition
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.runtime import update_capability_index
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    check_step_safety_text as _sh_check_step_safety_text,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    is_safe_cached_label as _sh_is_safe_cached_label,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_canonical_workflows as _sh_match_canonical_workflows,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_single_session_skeletons as _sh_match_single_session_skeletons,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_spec_by_motifs as _sh_match_spec_by_motifs,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_spec_by_skeletons as _sh_match_spec_by_skeletons,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    scar_utility_key as _sh_scar_utility_key,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    validate_script_ast_safety as _sh_validate_script_ast_safety,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    as_str_list as _as_str_list,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    build_command_regex as _build_command_regex,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    collapse_ws as _collapse_ws,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_command_from_text as _extract_command_from_text,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_exit_code_from_text as _extract_exit_code_from_text,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_file_line as _extract_file_line,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_scar_id as _extract_scar_id,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_scar_tokens as _extract_scar_tokens,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    fast_parse_ts_seconds as _fast_parse_ts_seconds,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    format_utc as _format_utc,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    glob_prefix_key as _glob_prefix_key,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    is_exact_int as _is_exact_int,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    is_scar_expired as _is_scar_expired,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_lf as _normalize_lf,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_severity as _normalize_severity,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_sha256 as _normalize_sha256,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_source as _normalize_source,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    parse_iso_utc as _parse_iso_utc,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    scar_fingerprint as _scar_fingerprint,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    sha256_file_hex as _sha256_file_hex,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    sha256_text as _sha256_text,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import slugify as _slugify
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    truncate as _truncate,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import utc_now as _utc_now
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_SCAR_TTL_DAYS",
    "DEFAULT_SCAR_TTL_WAVES",
    "PROVENANCE_DRY_RUN_PREVIEW",
    "PROVENANCE_LIVE",
    "PROVENANCE_SHADOW_DRY_RUN",
    "SCHEMA_VERSION",
    "CompiledSmartScriptCandidate",
    "GraveyardHarvestReport",
    "HarvestedScar",
    "TraceCompilerReport",
    "compile_traces_to_smartscripts",
    "harvest_graveyard_antibodies",
    "run_reflex_harvest",
]


def _facade() -> Any:
    return sys.modules[__name__]


# ---------------------------------------------------------------------------
# Graveyard Facade Wrappers (preserve monkeypatch/mock forwarding)
# ---------------------------------------------------------------------------


def _materialize_existing_graveyard(
    graveyard_path: Path,
    now_dt: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]]:
    return _graveyard_cell._materialize_existing_graveyard(
        graveyard_path, now_dt, facade=_facade()
    )


def _ensure_scar_fingerprint(scar: Mapping[str, Any]) -> str:
    return _graveyard_cell._ensure_scar_fingerprint(scar, facade=_facade())


def _fetch_gh_closed_bugs_with_diagnostics(
    repo_root: Path | None,
) -> tuple[list[dict[str, Any]], str | None]:
    return _graveyard_cell._fetch_gh_closed_bugs_with_diagnostics(
        repo_root, facade=_facade()
    )


def _fetch_gh_closed_bugs(repo_root: Path | None) -> list[dict[str, Any]]:
    return _graveyard_cell._fetch_gh_closed_bugs(repo_root, facade=_facade())


def _collect_friction_candidates(
    ops_dir: Path,
    *,
    repo_root: Path | None,
    friction_sources: Sequence[Path | str] | None,
    bug_issues: Sequence[Mapping[str, Any]] | None,
    fetch_gh_bugs: bool,
    warnings: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    return _graveyard_cell._collect_friction_candidates(
        ops_dir,
        repo_root=repo_root,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        fetch_gh_bugs=fetch_gh_bugs,
        warnings=warnings,
        facade=_facade(),
    )


def _validate_and_promote_candidate(
    raw: Mapping[str, Any],
    *,
    ops_dir: Path,
    repo_root: Path | None,
    now_dt: datetime,
    ttl_days: int,
    ttl_waves: int,
) -> tuple[HarvestedScar | None, str]:
    return _graveyard_cell._validate_and_promote_candidate(
        raw,
        ops_dir=ops_dir,
        repo_root=repo_root,
        now_dt=now_dt,
        ttl_days=ttl_days,
        ttl_waves=ttl_waves,
        facade=_facade(),
    )


def _scar_utility_key(scar: Mapping[str, Any], now_dt: datetime) -> tuple[int, float, str]:
    return _graveyard_cell._scar_utility_key(scar, now_dt, facade=_facade())


def _compile_graveyard_index(
    active_scars: Sequence[Mapping[str, Any]],
    *,
    graveyard_path: Path,
    now_dt: datetime,
) -> dict[str, Any]:
    return _graveyard_cell._compile_graveyard_index(
        active_scars,
        graveyard_path=graveyard_path,
        now_dt=now_dt,
        facade=_facade(),
    )


def harvest_graveyard_antibodies(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    dry_run: bool = True,
    ttl_days: int = DEFAULT_SCAR_TTL_DAYS,
    ttl_waves: int = DEFAULT_SCAR_TTL_WAVES,
    fetch_gh_bugs: bool = False,
) -> GraveyardHarvestReport:
    """Harvest receipt-verified v2.0 graveyard antibodies under fail-closed NC-RSI-1 gating."""
    return _graveyard_cell.harvest_graveyard_antibodies(
        ops_dir,
        repo_root=repo_root,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        dry_run=dry_run,
        ttl_days=ttl_days,
        ttl_waves=ttl_waves,
        fetch_gh_bugs=fetch_gh_bugs,
        facade=_facade(),
    )


# ---------------------------------------------------------------------------
# Trace Compiler Facade Wrappers (preserve monkeypatch/mock forwarding)
# ---------------------------------------------------------------------------


def _check_step_safety_text(token: str) -> str:
    return _trace_compiler_cell._check_step_safety_text(token, facade=_facade())


def _stream_trace_sessions(
    traces_path: Path,
) -> tuple[list[list[str]], list[list[str]], int, int, float, dict[str, set[str]]]:
    return _trace_compiler_cell._stream_trace_sessions(traces_path, facade=_facade())


def _validate_script_ast_safety(source: str) -> tuple[bool, str]:
    return _trace_compiler_cell._validate_script_ast_safety(source, facade=_facade())


def _generate_candidate_script(manifest: SmartScriptManifest, motif: Sequence[str]) -> str:
    return _trace_compiler_cell._generate_candidate_script(manifest, motif, facade=_facade())


def _verify_candidate_static_safety(
    script_source: str,
    manifest: SmartScriptManifest,
    *,
    allowed_provenances: frozenset[str] | set[str] | tuple[str, ...] = (
        PROVENANCE_LIVE,
        PROVENANCE_SHADOW_DRY_RUN,
        PROVENANCE_DRY_RUN_PREVIEW,
    ),
) -> tuple[bool, str]:
    return _trace_compiler_cell._verify_candidate_static_safety(
        script_source,
        manifest,
        allowed_provenances=allowed_provenances,
        facade=_facade(),
    )


def _verify_candidate_shadow_parity(
    script_source: str,
    manifest: SmartScriptManifest,
) -> tuple[bool, str]:
    return _trace_compiler_cell._verify_candidate_shadow_parity(
        script_source, manifest, facade=_facade()
    )


def _build_manifest_for_workflow(
    *,
    skill_id: str,
    workflow_name: str,
    steps_spec: Sequence[tuple[str, str, dict[str, Any]]],
    motif: Sequence[str],
    occurrences: int,
    now_iso: str,
    provenance: str = PROVENANCE_SHADOW_DRY_RUN,
    verified_run_count: int = 0,
) -> tuple[SmartScriptManifest, str]:
    return _trace_compiler_cell._build_manifest_for_workflow(
        skill_id=skill_id,
        workflow_name=workflow_name,
        steps_spec=steps_spec,
        motif=motif,
        occurrences=occurrences,
        now_iso=now_iso,
        provenance=provenance,
        verified_run_count=verified_run_count,
        facade=_facade(),
    )


def _is_safe_cached_label(label: str, cache: dict[str, bool]) -> bool:
    return _trace_compiler_cell._is_safe_cached_label(label, cache, facade=_facade())


def _match_single_session_skeletons(
    toks: Sequence[str],
    skels: Sequence[str],
    skel_groups: Sequence[Sequence[str]],
    excludes: Sequence[str],
    skel_safe_cache: dict[str, bool],
) -> tuple[str, ...] | None:
    return _trace_compiler_cell._match_single_session_skeletons(
        toks, skels, skel_groups, excludes, skel_safe_cache, facade=_facade()
    )


def _match_spec_by_skeletons(
    spec: dict[str, Any],
    sessions: Sequence[Sequence[str]],
    session_skels: Sequence[Sequence[str]],
    min_occurrences: int,
    skel_safe_cache: dict[str, bool],
) -> tuple[tuple[str, ...] | None, int]:
    return _trace_compiler_cell._match_spec_by_skeletons(
        spec, sessions, session_skels, min_occurrences, skel_safe_cache, facade=_facade()
    )


def _match_spec_by_motifs(
    spec: dict[str, Any],
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    best_motif: tuple[str, ...] | None,
    best_count: int,
) -> tuple[tuple[str, ...] | None, int]:
    return _trace_compiler_cell._match_spec_by_motifs(
        spec, motif_counts, min_occurrences, best_motif, best_count
    )


def _match_canonical_workflows(
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    *,
    sessions: Sequence[Sequence[str]] = (),
    session_skels: Sequence[Sequence[str]] = (),
) -> list[tuple[dict[str, Any], tuple[str, ...], int]]:
    return _trace_compiler_cell._match_canonical_workflows(
        motif_counts,
        min_occurrences,
        sessions=sessions,
        session_skels=session_skels,
        facade=_facade(),
    )


def _update_capability_index_preserving_existing(smartscripts_dir: Path) -> Path:
    return _trace_compiler_cell._update_capability_index_preserving_existing(
        smartscripts_dir, facade=_facade()
    )


def compile_traces_to_smartscripts(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    traces_path: Path | str | None = None,
    smartscripts_dir: Path | str | None = None,
    dry_run: bool = True,
    min_occurrences: int = 3,
    max_candidates: int = 8,
) -> TraceCompilerReport:
    """Stream cognitive traces in O(N) and compile 2x-shadow-verified SmartScript packages."""
    return _trace_compiler_cell.compile_traces_to_smartscripts(
        ops_dir,
        repo_root=repo_root,
        traces_path=traces_path,
        smartscripts_dir=smartscripts_dir,
        dry_run=dry_run,
        min_occurrences=min_occurrences,
        max_candidates=max_candidates,
        facade=_facade(),
    )


# ---------------------------------------------------------------------------
# Combined Entry Point
# ---------------------------------------------------------------------------


def run_reflex_harvest(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    fetch_gh_bugs: bool = False,
) -> dict[str, Any]:
    """Run both graveyard antibody harvesting and trace-to-SmartScript compilation."""
    t0 = time.perf_counter()
    graveyard_report = harvest_graveyard_antibodies(
        ops_dir,
        repo_root=repo_root,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        dry_run=dry_run,
        fetch_gh_bugs=fetch_gh_bugs,
    )
    smartscript_report = compile_traces_to_smartscripts(
        ops_dir,
        repo_root=repo_root,
        dry_run=dry_run,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "schema_version": SCHEMA_VERSION,
        "dry_run": bool(dry_run),
        "graveyard": graveyard_report.to_dict(),
        "smartscripts": smartscript_report.to_dict(),
        "elapsed_ms": elapsed_ms,
    }
