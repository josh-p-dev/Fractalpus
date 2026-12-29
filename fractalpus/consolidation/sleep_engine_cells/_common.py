"""Shared constants, canonical serialization, hashing, and atomic I/O helpers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
import argparse
import ast
import dataclasses
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from fractalpus.consolidation.overlay_evolver import EXIT_REGRESSION
from fractalpus.consolidation.overlay_evolver import compare_release_receipts

ReleaseRunReceipt = dict[str, Any]
from fractalpus.autophagy.entropy_reaper_bot import run_entropy_reaper_bot
from fractalpus.consolidation.expensive_success import scan_expensive_successes
from fractalpus.consolidation.overlay_evolver import OverlayEvolutionReport
from fractalpus.consolidation.overlay_evolver import OverlayProposal
from fractalpus.consolidation.overlay_evolver import evolve_specialization_overlays
from fractalpus.consolidation.reflex_harvester import GraveyardHarvestReport
from fractalpus.consolidation.reflex_harvester import TraceCompilerReport
from fractalpus.consolidation.reflex_harvester import compile_traces_to_smartscripts
from fractalpus.consolidation.reflex_harvester import harvest_graveyard_antibodies
from fractalpus.consolidation.semantic_correction import run_semantic_correction_pass
from fractalpus.consolidation.shift_compactor import run_shift_compaction
from fractalpus.economics.pareto_bandit import ArmSpec
from fractalpus.economics.pareto_bandit import ParetoBandit
from fractalpus.economics.pareto_bandit import TradeoffVector
from fractalpus.effective_work import is_live_event
from fractalpus.effective_work import observed_savings
from fractalpus.eval.consequential_perturbation import build_flattening_realm_pack
from fractalpus.eval.consequential_perturbation import canonical_semantic_state_digest
from fractalpus.eval.consequential_perturbation import evaluate_flattening_realm
from fractalpus.eval.consequential_perturbation import score_intervention_outcome
from fractalpus.eval.consequential_perturbation import should_trigger_intelligence
EvolutionDaemonConfig = dict[str, Any]


def run_evolution_daemon(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("fractalpus.evolution.gepa_dgm_daemon was retired in v5.5.0 (see archive/frontier-2026-12-28).")
from fractalpus.immune.immune_loop import run_immune_cycle
def scan_and_compile_taste_sauce(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("fractalpus.smartscripts.taste_sauce_compiler was retired in v5.5.0.")
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.vitals.pareto_radar import compute_pareto_radar

from . import get_facade_module

def _facade(name: str, fallback: Any) -> Any:
    """Resolve ``name`` through the active ``sleep_engine`` facade for monkeypatch safety."""
    mod = get_facade_module()
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return fallback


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
    return hashlib.sha256(_facade("_canonical_json", _canonical_json)(payload).encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write LF-normalized JSON via same-dir temp file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = (json.dumps(dict(payload), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with _facade("os", os).fdopen(fd, "wb") as fh:
            fh.write(rendered)
            fh.flush()
            try:
                _facade("os", os).fsync(fh.fileno())
            except OSError:
                pass
        for attempt in range(5):
            try:
                _facade("os", os).replace(tmp_name, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                _facade("time", time).sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            _facade("os", os).unlink(tmp_name)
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
