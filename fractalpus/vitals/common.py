"""Shared constants, path anchors, config/IO helpers, and time utilities for org vitals."""

from __future__ import annotations

import importlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except (ImportError, ModuleNotFoundError):
    def windows_silent_subprocess_kwargs() -> dict[str, int]:
        return {"creationflags": 0x08000000} if os.name == "nt" else {}

# Canonical package path anchors (module lives at fractalpus/vitals/common.py).
FRACTALPUS_PKG_DIR: Path = Path(__file__).resolve().parent.parent


def _resolve_repo_root() -> Path:
    """Resolve plugin/repo root cleanly in both repo checkouts and installed wheels."""
    try:
        from fractalpus._paths import get_plugin_root

        root = get_plugin_root()
        if (root / "scripts").is_dir():
            return root
    except Exception:
        pass
    bundled = FRACTALPUS_PKG_DIR / "_plugin_root"
    if (bundled / "scripts").is_dir():
        return bundled
    return FRACTALPUS_PKG_DIR.parent


REPO_ROOT: Path = _resolve_repo_root()
SCRIPTS_DIR: Path = REPO_ROOT / "scripts"

# Single source of truth for schema / release version 3.0.0.
SEMVER_3_0_0: str = "3.0.0"


KNOWN_LIVE_HOOK_KEYS: frozenset[str] = frozenset(
    {
        "tool_output_filter",
        "post_tool_use_filter",
        "done_audit",
        "pr_risk",
        "merge_train_pr_gate",
        "watch",
        "watch_ingest",
        "routing_bandit",
        "route_model",
    }
)


TERMINAL_WITNESS_STAGES: frozenset[str] = frozenset(
    {
        "independently_witnessed_effect",
        "witnessed",
        "witnessed_effect",
        "effect_witnessed",
        "terminal_success",
    }
)


_FAILURE_WITNESS_STAGES: frozenset[str] = frozenset(
    {"failure", "error", "timeout", "failed"}
)


_ATTEMPT_WITNESS_STAGES: frozenset[str] = frozenset(
    {"attempt", "cache_hit", "attempt_or_valid_cache_hit"}
)


HIGH_EFFORT_GEARS: frozenset[str] = frozenset(
    {
        "high",
        "overdrive",
        "full-effort",
        "full_effort",
    }
)


HEALTH_STATES: frozenset[str] = frozenset(
    {
        "disabled",
        "no_opportunity",
        "telemetry_unknown",
        "degraded",
        "healthy",
    }
)


HUMAN_INTERVENTION_LEDGER: tuple[dict[str, str], ...] = (
    {
        "id": "jev_dormancy_key_mismatch",
        "human_evidence": "Jev hooks stayed dormant because post_tool_use_filter was stripped or mismatched in config overlays.",
        "org_observable_source": "scripts/org_vitals.py:load_raw_jev_overlay + _check_config_keys + _check_jev_live",
        "detector_test": "tests/test_org_vitals_meta_rsi.py::test_config_key_alias_vs_typo_alarm",
    },
    {
        "id": "jev_tile_search_timeout_misattribution",
        "human_evidence": "Multi-tile timeout in jev_tile_search was misattributed as source=jev and triggered evict_to_graveyard.",
        "org_observable_source": "hooks/tool_output_spooled_filter.py coverage/failure_reasons receipt contract",
        "detector_test": "tests/test_tool_output_spooled_filter.py::test_p0a_total_timeout_never_jev_never_evicted",
    },
    {
        "id": "rsi_metrics_goodhart_done_json",
        "human_evidence": "cost_per_verified_slice could be gamed by emitting multiple DONE.json reports for a single logical completion.",
        "org_observable_source": "scripts/org_vitals.py:dedup_done_audit_receipts + hooks/post_tool_use.py done_audit_dedup.jsonl",
        "detector_test": "tests/test_org_vitals_meta_rsi.py::test_p0b_dedup_done_audit_receipts_and_post_tool_use_dedup",
    },
    {
        "id": "watch_wake_mode_serialized_rpc_stall",
        "human_evidence": "watch --wake-mode any blocked on serialized remote state RPCs instead of local bounded checks.",
        "org_observable_source": "scripts/org_vitals.py:reconcile_observer_events + fast_local_only bounded execution",
        "detector_test": "tests/test_org_vitals_meta_rsi.py::test_p0b_observer_mid_shift_silence_and_expiry",
    },
    {
        "id": "serial_coordinator_churn_and_waterfall_blindness",
        "human_evidence": "RSI and vitals missed serial coordinator churn, hollow 1->1->1 telephone chains, sequential launch waterfalls, and L3 solo builders.",
        "org_observable_source": "scripts/org_vitals.py:check_topology_parallelism + _check_topology_parallelism + run_vitals",
        "detector_test": "tests/test_rsi_antiserial_self_awareness.py::test_vitals_flags_serial_coordinator_churn_and_hollow_chain",
    },
)


_FEAT_FIX_RE = re.compile(r"^(feat|fix)(\([^)]*\))?!?:", re.IGNORECASE)


_TOP_LEVEL_SECTIONS: tuple[str, ...] = (
    "jev",
    "ghost_hands",
    "ghost_hands",
    "gear_state",
    "github",
    "paths",
    "models",
    "proportional_effort",
    "gear_shifting",
    "jev_gates",
)


_GIT_TIMEOUT_SECONDS = 5.0


_SHOWCASE_STALE_THRESHOLD = 3


_ADVISORY_SEVERITY = "advisory"


_OBSERVER_EXPECTED_FILENAME = "observer_expected.jsonl"


_OBSERVER_WITNESSED_FILENAME = "observer_witnessed.jsonl"


OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED = 100


BOARD_AUDIT_CACHE_SCHEMA = "board_audit_cache.v1"


BOARD_AUDIT_CACHE_RELPATH = Path(".ops") / "board_audit_cache.json"


ALARM_REMEDIATION_HINTS: dict[str, str] = {
    "HOLLOW_TELEPHONE_CHAIN": (
        "Collapse the 1->1->1 chain: use `fractalpus bus launch-sniper` for <4-file work "
        "or fan out >=2 disjoint children/leaf subagents at the terminal coordinator."
    ),
    "COORDINATOR_SERIAL_CHURN": (
        "Delegate execution via `fractalpus bus launch --manifest <MANIFEST.json>` "
        "and keep coordinators under 30 steps/wave."
    ),
    "SERIAL_WATERFALL_WAVE": (
        "Launch disjoint lanes concurrently in one manifest batch instead of sequentially "
        "and stream-merge green PRs."
    ),
    "L3_SOLO_BUILDER": (
        "Delegate atomic leaf slices (impl/test/docs/verifier) inside L3 via `invoke_subagent` "
        "or `/swarm` and record `l3_subagents_count >= 1` in DONE.json."
    ),
    "CONFIG_KEY_TYPO": (
        "Rename or remove the unknown key in `.ops/fractalpus.json` or user config overlay "
        "so it matches `KNOWN_LIVE_HOOK_KEYS`."
    ),
    "SUBSYSTEM_DORMANT": (
        "Enable the subsystem in config and verify recent live receipts under `.ops/`."
    ),
    "EXPIRED_CONSTRAINT": (
        "Review and renew or remove the expired constraint in `fractalpus.config.json` / `.ops/fractalpus.json`."
    ),
    "SUPERSEDED_CONSTRAINT": (
        "Remove or archive the superseded constraint in `fractalpus.config.json` / `.ops/fractalpus.json`."
    ),
    "SHOWCASE_STALE": (
        "Refresh the showcase/docs summary to reflect the latest merged `feat:`/`fix:` commits."
    ),
    "BACKLOG_STARVED": (
        "Seed ready creative `feature` tickets for peer/local queues via `fractalpus board`."
    ),
    "ASTRA_COVERAGE_ADVISORY": (
        "Run a scoped peer sniper pass (`scripts/invoke_astra_portable.py`) on high-risk PRs "
        "and persist the receipt under `.ops/`."
    ),
    "GH_ALL_ABSTAINED": (
        "Inspect Ghost Hands preconditions/policy thresholds and verify an owned target window is visible."
    ),
    "GH_NO_LIVE_SUCCESS": (
        "Check recent Ghost Hands outcome logs under `.ops/` for action errors and rerun the live probe."
    ),
    "PLUGIN_VERSION_DRIFT": (
        "Sync the installed Fractalpus plugin with the repo version using `fractalpus upgrade`."
    ),
    "COMPOUNDING_HOOKS_UNWIRED": (
        "Wire the missing hook entries in the plugin/repo hook config and rerun `org_vitals.py`."
    ),
    "BORAX_P0_STUB_DETECTED": (
        "Replace placeholder stubs in production code with real implementations or explicit errors."
    ),
    "ORGAN_ACTIVATION_FAILED": (
        "Run `python -m fractalpus.organ_activation_audit --strict --json` to inspect failing "
        "organs (SHADOW_ONLY/FLAG_GATED/BYPASSED/HALF_WIRED) and restore active default wiring."
    ),
    "ORGAN_DORMANT": (
        "Exercise the dormant organ through its default live path or inspect `.ops/` receipts "
        "to confirm recent runtime execution."
    ),
    "REGISTRY_WORKTREE_HYGIENE": (
        "Prune stale registry entries and remove orphaned worktrees with `git worktree remove`."
    ),
    "OBSERVER_MISSED_EVENT": (
        "Inspect `.ops/observer_expected.jsonl` vs `.ops/observer_witnessed.jsonl` and restore "
        "the missing witness path."
    ),
    "TELEMETRY_UNKNOWN": (
        "Verify the upstream observer heartbeat is running and writing recent timestamps to `.ops/`."
    ),
    "BOARD_STALE_IN_PROGRESS": (
        "Run `python scripts/gh_board.py audit --json` and move or refresh stale `in_progress` "
        "issues (or add `board:protect` if intentionally parked)."
    ),
    "BOARD_MEGA_EPIC_STARVED": (
        "Seed next-generation child issues under starved persistent mega-epics via "
        "`fractalpus board create --epic <N>` (never close persistent mega-epics just "
        "because old child PRs referenced them)."
    ),
    "RED_PR_STALLED": (
        "Inspect the failing check log via `ci_failure_triage.py`, fix the root-cause "
        "failure in the PR worktree, re-run targeted tests, and push to unblock the PR."
    ),
    "GREEN_PR_STARVED": (
        "Check release hold and merge-train lock status (`fractalpus train lock-status`), "
        "clear stale locks or wake the merge-train coordinator, and land the green PR."
    ),
    "STALLED_LANE_OR_SNIPER": (
        "Check the stalled lane/sniper transcript and durable bus inbox; nudge, rotate, "
        "or retire the shift card so work does not stall silently."
    ),
    "REPEATED_FAILURE_FAMILY": (
        "A failure family recurred across multiple PRs; apply the synthesized systemic "
        "cure proposal (shared helper, pre-push hook, or guard test) before retrying."
    ),
}


_REAL_PATH_HOME = Path.home


_RECEIPT_TS_FIELDS: tuple[str, ...] = (
    "ts",
    "ts_utc",
    "timestamp",
    "timestamp_utc",
    "recorded_at",
    "completed_utc",
    "created_utc",
    "time",
)


_MANUAL_ROUTING_EVENTS: frozenset[str] = frozenset(
    {"gear_shift", "config_change", "manual_gear_shift", "gear_set"}
)


_INVALID_JEV_STATUSES: frozenset[str] = frozenset(
    {
        "manual",
        "dry_run",
        "dry-run",
        "skipped",
        "dedup_skipped",
        "unavailable",
        "offline",
        "offline_deterministic",
        "error",
        "failed",
        "timeout",
    }
)


_INVALID_JEV_SOURCES: frozenset[str] = frozenset(
    {
        "offline_deterministic",
        "offline",
        "dry_run",
        "unavailable",
        "error",
        "failed",
        "skipped",
        "manual",
        "fixture",
        "jev_file",
        "deterministic_fallback",
    }
)


_VALID_JEV_STATUSES: frozenset[str] = frozenset(
    {"ok", "pass", "passed", "success", "completed", "live", "jev_ok"}
)


_VALID_DONE_AUDIT_STATUSES: frozenset[str] = frozenset(
    {"ok", "pass", "passed", "completed", "success"}
)


_INVALID_ASTRA_STATUSES: frozenset[str] = frozenset(
    {
        "skipped",
        "dry_run",
        "dry-run",
        "error",
        "unavailable",
        "failed",
        "timeout",
        "disabled",
        "pending",
        "running",
        "not_run",
        "none",
    }
)


_INVALID_ASTRA_VERDICTS: frozenset[str] = frozenset(
    {
        "skipped",
        "dry_run",
        "dry-run",
        "error",
        "unavailable",
        "failed",
        "timeout",
        "disabled",
        "not_run",
    }
)


_VALID_ASTRA_VERDICTS: frozenset[str] = frozenset(
    {"pass", "passed", "ok", "approved", "clean", "block", "changes_requested"}
)


_VALID_PORTABLE_ASTRA_MODES: frozenset[str] = frozenset({"audit", "review", "challenger"})


_ASTRA_SCAN_MAX_DEPTH = 4


_ASTRA_SCAN_MAX_DIRS = 200


_TOPO_TS_KEYS: tuple[str, ...] = (
    "launch_utc",
    "started_utc",
    "created_utc",
    "completed_utc",
    "finished_utc",
)


_TOPO_NON_BUILDER_ROLES: frozenset[str] = frozenset(
    {"verifier", "chief_of_staff", "scout", "sniper"}
)


_TOPO_COORDINATOR_TIERS: frozenset[str] = frozenset({"L0", "L1", "L2"})


_TOPO_TOUCHED_LIST_KEYS: tuple[str, ...] = (
    "files_changed",
    "touched_files",
    "changed_files",
    "owned_files",
    "modified_files",
)


_TOPO_TOUCHED_COUNT_KEYS: tuple[str, ...] = (
    "files_changed_count",
    "touched_files_count",
)


_COLD_RECEIPT_PATTERNS: tuple[str, ...] = (
    "routing_ledger.jsonl",
    "jev_*.jsonl",
    "done_audit_dedup.jsonl",
    "astra_audit*.json",
    "*astra*.jsonl",
    "merge_train*.json",
)


_TOPO_CHILD_COUNT_KEYS = (
    "child_count",
    "children_count",
    "subagents_count",
    "fanout_width",
    "spawned_children",
)


_TOPO_CHILD_REF_KEYS = ("children", "child_cids", "lanes")


_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


_PYPROJECT_PROJECT_SECTION_RE = re.compile(
    r"^\[project\][ \t]*\r?\n(.*?)(?=^\[|\Z)",
    re.MULTILINE | re.DOTALL,
)


_PYPROJECT_NAME_RE = re.compile(
    r'^[ \t]*name[ \t]*=[ \t]*(?:"([^"]+)"|\'([^\']+)\')',
    re.MULTILINE,
)


_PYPROJECT_VERSION_RE = re.compile(
    r'^[ \t]*version[ \t]*=[ \t]*(?:"([^"]+)"|\'([^\']+)\')',
    re.MULTILINE,
)


JEV_OUTCOMES_FILENAME = "jev_outcomes.jsonl"


JEV_THRESHOLDS_FILENAME = "jev_thresholds.json"


CANONICAL_JEV_LABELS: tuple[str, ...] = (
    "reread_spool_occurred",
    "defect_confirmed_fixed",
    "audit_false_positive",
    "merge_regression",
)


_CALIBRATION_ADVISORY_MIN_N = 10


_CALIBRATION_AUTOTUNE_MIN_N = 20


_CALIBRATION_IMPROVEMENT_MIN = 0.02


_CALIBRATION_REQUIRED_WINDOWS = 2


_CALIBRATION_MAX_STEP_DELTA = 0.05


_CALIBRATION_THRESHOLD_MIN = 0.25


_CALIBRATION_THRESHOLD_MAX = 0.85


_CALIBRATION_ROLLBACK_DEGRADATION = 0.05


_CALIBRATION_ROLLBACK_WINDOW = 20


_CALIBRATION_DEFAULT_THRESHOLD = 0.50


_CALIBRATION_EXPIRY_DAYS = 30


_CALIBRATION_MAX_QUARANTINE_SAMPLES = 20


_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "done", "completed"}
)


_PR_FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    {
        "FAILURE",
        "TIMED_OUT",
        "CANCELLED",
        "ACTION_REQUIRED",
        "STARTUP_FAILURE",
        "ERROR",
        "STALE",
    }
)


_PR_PASSING_CONCLUSIONS: frozenset[str] = frozenset(
    {"SUCCESS", "NEUTRAL", "SKIPPED"}
)


_PR_FAILING_STATES: frozenset[str] = frozenset({"FAILURE", "ERROR"})


_PR_PASSING_STATES: frozenset[str] = frozenset({"SUCCESS"})


_PR_TICKET_RE = re.compile(r"#(\d+)\b")


_MERGE_TRAIN_ROLE_RE = re.compile(r"merge[-_\s]?train|\btrain\b", re.IGNORECASE)


_GH_RUN_ID_RE = re.compile(r"/runs/(\d+)")


_OWNER_LEVEL_PRIORITY: dict[str, int] = {"L2": 0, "L1": 1, "L3": 2, "L4": 3, "L0": 4}


_RADAR_ALERTS_FILENAME = "friction_radar_alerts.jsonl"


_WARNING_SEVERITIES: frozenset[str] = frozenset(
    {"warning", "alarm", "error", "critical", "degraded"}
)


_SIBLING_LOADER_LOCK = threading.Lock()


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    with _SIBLING_LOADER_LOCK:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = SCRIPTS_DIR / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return mod


def _load_emit_summary() -> Any:
    """Load emit_summary from summary_emitter without bare scripts imports or sys.path mutation."""
    try:
        from summary_emitter import emit_summary as _fn  # type: ignore[import-not-found]
        return _fn
    except ImportError:
        pass
    try:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter", base_dir=SCRIPTS_DIR
        )
        if _se_mod is not None and hasattr(_se_mod, "emit_summary"):
            return _se_mod.emit_summary
    except Exception:
        pass

    def _fallback_emit_summary(payload: Any, *, stream: Any = None, **_kwargs: Any) -> None:
        (stream or sys.stdout).write(
            json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
        )

    return _fallback_emit_summary


emit_summary = _load_emit_summary()


def get_remediation_hint(code: str) -> str:
    """Return an actionable remediation hint for ``code``, or ``''`` if unknown."""
    return ALARM_REMEDIATION_HINTS.get(str(code or "").strip(), "")


def _deep_merge_dict(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base`` without dropping siblings."""
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge_dict(existing, value)
        elif isinstance(value, Mapping):
            merged[key] = _deep_merge_dict({}, value)
        else:
            merged[key] = value
    return merged


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from ``path``, returning ``None`` on missing/corrupt data."""
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _read_jsonl_objects(
    path: Path,
    *,
    max_tail_bytes: int | None = 256 * 1024,
) -> list[dict[str, Any]]:
    """Read valid JSON object lines from a JSONL file (missing/corrupt lines ignored).

    By default, bounds reads to the trailing ``max_tail_bytes`` (256 KiB) and
    discards a partial first line when seeking mid-file. Pass
    ``max_tail_bytes=None`` to read the entire file.
    """
    records: list[dict[str, Any]] = []
    try:
        if not path.is_file():
            return records
        if max_tail_bytes is not None:
            if max_tail_bytes <= 0:
                return records
            file_size = path.stat().st_size
            if file_size > max_tail_bytes:
                with path.open("rb") as handle:
                    handle.seek(file_size - max_tail_bytes)
                    raw = handle.read()
                if b"\n" in raw:
                    raw = raw.split(b"\n", 1)[1]
                else:
                    return records
                lines: Sequence[str] = raw.decode("utf-8", errors="replace").splitlines()
            else:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    lines = handle.read().splitlines()
        else:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except (ValueError, TypeError):
                continue
            if isinstance(item, dict):
                records.append(item)
    except OSError:
        return []
    return records


def _resolve_home_dir() -> Path:
    """Resolve user home, honoring monkeypatched Path.home(), then HOME, then USERPROFILE."""
    if getattr(Path.home, "__func__", None) is not getattr(_REAL_PATH_HOME, "__func__", None):
        return Path.home()
    home_env = os.environ.get("HOME", "").strip()
    if home_env:
        return Path(home_env).expanduser()
    userprofile_env = os.environ.get("USERPROFILE", "").strip()
    if userprofile_env:
        return Path(userprofile_env).expanduser()
    return Path.home()


def _resolve_fractalpus_plugin_dir(plugins_dir: Path | str | None = None) -> Path:
    """Resolve the Fractalpus plugin directory without host fallback when explicit."""
    if plugins_dir is not None:
        base = Path(plugins_dir).expanduser()
        if (base / "plugin.json").is_file() or base.name.lower() == "fractalpus":
            return base
        return base / "fractalpus"
    return _resolve_home_dir() / ".gemini" / "config" / "plugins" / "fractalpus"


def _config_candidate_paths(
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
) -> list[Path]:
    """Return config paths in increasing precedence order (aligned with ``config_loader``)."""
    if config_path is not None:
        return [Path(config_path).expanduser()]
    home = _resolve_home_dir()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        paths = [Path(user_env).expanduser()]
    else:
        xdg_env = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_env:
            paths = [
                Path(xdg_env) / "fractalpus" / "config.json",
                home / ".fractalpus" / "config.json",
            ]
        else:
            paths = [
                home / ".config" / "fractalpus" / "config.json",
                home / ".fractalpus" / "config.json",
            ]
    paths.extend(
        [
            root / ".ops" / "ORG_CONFIG.json",
            root / ".ops" / "fractalpus.json",
            root / ".ops" / "fractalpus.local.json",
        ]
    )
    explicit_env = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_env:
        paths.append(Path(explicit_env).expanduser())
    return paths


def load_raw_jev_overlay(
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load and deep-merge raw JSON config overlays without stripping unknown keys.

    If ``config_path`` is provided, only that file is read. Otherwise reads user
    config (``FRACTALPUS_USER_CONFIG`` or ``~/.config/fractalpus/config.json`` +
    ``~/.fractalpus/config.json``), repo overlays (``ORG_CONFIG.json``,
    ``fractalpus.json``, ``fractalpus.local.json``), and ``FRACTALPUS_CONFIG``
    in increasing precedence order.
    """
    merged: dict[str, Any] = {section: {} for section in _TOP_LEVEL_SECTIONS}
    sources: list[str] = []

    for path in _config_candidate_paths(repo_root=repo_root, config_path=config_path):
        data = _read_json_object(path)
        if data is None:
            continue
        sources.append(str(path))
        for section in _TOP_LEVEL_SECTIONS:
            value = data.get(section)
            if isinstance(value, dict):
                merged[section] = _deep_merge_dict(merged[section], value)

    merged["sources"] = sources
    return merged


def _resolve_active_gear(gear_state: Mapping[str, Any]) -> str:
    """Resolve normalized lowercase active gear string (default ``'cruise'``)."""
    for key in ("active_gear", "current", "default"):
        val = gear_state.get(key)
        if isinstance(val, str):
            normalized = val.strip().lower()
            if normalized:
                return normalized
    return "cruise"


def _count_non_empty_lines(path: Path) -> int:
    """Count non-empty, non-whitespace lines in a text file."""
    count = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    count += 1
    except OSError:
        return 0
    return count


def _run_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only git command, returning ``None`` if git is unavailable or times out."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _parse_iso_utc(raw: Any) -> float | None:
    """Safely parse an ISO-8601 UTC timestamp string (supporting trailing ``Z``)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _safe_int(raw: Any) -> int | None:
    """Convert ``raw`` to int, rejecting booleans and unparseable values."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _parse_numeric_ts(value: Any) -> float | None:
    """Return a float timestamp if ``value`` is a non-bool int/float, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _parse_any_ts(raw: Any) -> float | None:
    """Parse an ISO-8601 string or epoch numeric value into a UTC timestamp."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        ts = _parse_iso_utc(raw)
        if ts is not None:
            return ts
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else None
        except ValueError:
            return None
    return None


def _atomic_write_json_file(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to ``target_path`` using mkstemp + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(target_path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _append_jsonl_fsync(target_path: Path, record: Mapping[str, Any]) -> None:
    """Append one JSONL line to ``target_path`` with flush + fsync."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with target_path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _import_sibling_script(name: str) -> Any:
    """Import a sibling script from the same directory, even under ``python -I``."""
    if name in sys.modules:
        return sys.modules[name]
    base_dir = SCRIPTS_DIR
    load_sibling_module = _load_sibling_loader().load_sibling_module
    script_path = base_dir / f"{name}.py"
    if script_path.is_file():
        return load_sibling_module(name, base_dir=base_dir)
    return importlib.import_module(name)


def _is_cold_day1_repo(root: Path, ops_dir: Path, topo_check: Mapping[str, Any]) -> bool:
    """Return True for a cold Day-1 repository with zero runtime artifacts/receipts."""
    has_marker = (
        (ops_dir / "MISSION.json").is_file()
        or (ops_dir / "CURRENT.md").is_file()
        or (root / ".git").exists()
    )
    if not has_marker:
        return False
    if int(topo_check.get("artifacts_scanned", 0)) != 0:
        return False
    if ops_dir.is_dir():
        for pattern in _COLD_RECEIPT_PATTERNS:
            try:
                if any(ops_dir.glob(pattern)):
                    return False
            except OSError:
                continue
    return True
