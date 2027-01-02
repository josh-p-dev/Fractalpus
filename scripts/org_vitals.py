#!/usr/bin/env python3
"""Meta-RSI organizational vitals and anti-dormancy detector.

Thin backward-compatible CLI & re-export facade over ``fractalpus.vitals``.
Pure Python 3.10+ stdlib. Fully repo-agnostic: inspects only the supplied
``--repo-root`` and user-level configuration overlays. Never reads, logs, or
echoes ``JEV_API_KEY`` or any secret values.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

_LOCAL_LOAD_LOCK = threading.RLock()
_STATIC_CACHE_LOCK = threading.Lock()
_GUARD_CACHE_TTL_SECONDS = 60.0


def _static_vital_cache_io() -> tuple[Callable[[str], dict[str, Any]], Callable[[str, dict[str, Any]], None]]:
    """Return disk-cache load/save functions without triggering doctor_cells package discovery."""
    common_mod = sys.modules.get("fractalpus.doctor_cells._common")
    if common_mod is None:
        common_path = (
            Path(__file__).resolve().parent.parent / "fractalpus" / "doctor_cells" / "_common.py"
        )
        if not common_path.is_file():
            try:
                import importlib

                common_mod = importlib.import_module("fractalpus.doctor_cells._common")
            except ImportError:
                common_mod = None
    if common_mod is not None:
        loader = getattr(common_mod, "_load_disk_cache", None)
        saver = getattr(common_mod, "_save_disk_cache", None)
        if callable(loader) and callable(saver):
            return loader, saver

    import tempfile

    def _cache_path(name: str) -> Path:
        safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in name)
        base = os.environ.get("FRACTALPUS_TMP_DIR", "").strip() or tempfile.gettempdir()
        return Path(base) / f"fractalpus-doctor-cache-{safe}.json"

    def _load(name: str) -> dict[str, Any]:
        path = _cache_path(name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save(name: str, payload: dict[str, Any]) -> None:
        path = _cache_path(name)
        with _STATIC_CACHE_LOCK:
            tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, path)
            except Exception:  # noqa: BLE001
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001, S110
                    pass

    return _load, _save


def _ensure_local_fractalpus_package(repo_root: Path) -> None:
    """Load the checkout's ``fractalpus`` package when not already loaded."""
    if "fractalpus" in sys.modules:
        return
    with _LOCAL_LOAD_LOCK:
        if "fractalpus" in sys.modules:
            return
        local_fp = (repo_root / "fractalpus").resolve()
        init_path = local_fp / "__init__.py"
        if not init_path.is_file():
            return
        spec = importlib.util.spec_from_file_location(
            "fractalpus",
            str(init_path),
            submodule_search_locations=[str(local_fp)],
        )
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        if "fractalpus" not in sys.modules:
            sys.modules["fractalpus"] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                if sys.modules.get("fractalpus") is module:
                    sys.modules.pop("fractalpus", None)
                raise


_ensure_local_fractalpus_package(Path(__file__).resolve().parent.parent)

# Preserve the legacy org_vitals import surface for callers of the original monolith.
from fractalpus.vitals.calibration import (  # noqa: F401
    _check_jev_calibration,
    _fallback_brier_score,
    _fallback_ece_10bin,
    _import_evolve_calibration,
    _normalize_ece_result,
    _suggest_calibrated_threshold,
    _validate_outcome_label,
    _validate_outcome_probability,
)
from fractalpus.vitals.checks_astra import (  # noqa: F401
    _check_astra_coverage,
    _collect_bounded_dirs,
    _count_astra_receipts,
    _discover_sibling_ops_runs_dirs,
    _has_receipt_timestamp,
    _is_ephemeral_worktree,
    _is_portable_astra_receipt_obj,
    _is_valid_astra_receipt_obj,
    _resolve_extra_astra_dirs,
    _resolve_proportional_effort_state,
    inspect_astra_coverage,
)
from fractalpus.vitals.checks_core import (  # noqa: F401
    _check_backlog_queue,
    _check_borax_stub_audit,
    _check_compiled_code_guards,
    _check_config_keys,
    _check_gh_outcomes,
    _check_jev_live,
    _check_showcase_sync,
    _count_jev_live_receipts,
    _is_receipt_recent,
    _is_valid_jev_routing_row,
)
from fractalpus.vitals.checks_hygiene import (  # noqa: F401
    _check_organ_activation,
    _check_registry_entry_staleness,
    _collect_enabled_hook_commands,
    _compare_semver,
    _derive_health_state,
    _parse_semver,
    _resolve_repo_version,
    _resolve_wheel_version,
    check_compounding_hooks_unwired,
    check_plugin_version_drift,
    check_registry_worktree_hygiene,
)
from fractalpus.vitals.checks_topology import (  # noqa: F401
    _check_topology_parallelism,
    _classify_topology_artifact,
    _extract_child_count,
    _extract_child_refs,
    _extract_touched_files_count,
    _has_real_leaf_fanout,
    _is_retired_record,
    _is_sniper_record,
    _iter_bounded_json_files,
    _normalize_level,
    _record_cid,
    _record_slot,
    check_topology_parallelism,
)
from fractalpus.vitals.common import (  # noqa: F401
    _ADVISORY_SEVERITY,
    _ASTRA_SCAN_MAX_DEPTH,
    _ASTRA_SCAN_MAX_DIRS,
    _ATTEMPT_WITNESS_STAGES,
    _CALIBRATION_ADVISORY_MIN_N,
    _CALIBRATION_AUTOTUNE_MIN_N,
    _CALIBRATION_DEFAULT_THRESHOLD,
    _CALIBRATION_EXPIRY_DAYS,
    _CALIBRATION_IMPROVEMENT_MIN,
    _CALIBRATION_MAX_QUARANTINE_SAMPLES,
    _CALIBRATION_MAX_STEP_DELTA,
    _CALIBRATION_REQUIRED_WINDOWS,
    _CALIBRATION_ROLLBACK_DEGRADATION,
    _CALIBRATION_ROLLBACK_WINDOW,
    _CALIBRATION_THRESHOLD_MAX,
    _CALIBRATION_THRESHOLD_MIN,
    _COLD_RECEIPT_PATTERNS,
    _FAILURE_WITNESS_STAGES,
    _FEAT_FIX_RE,
    _GH_RUN_ID_RE,
    _GIT_TIMEOUT_SECONDS,
    _INACTIVE_SHIFT_STATUSES,
    _INVALID_ASTRA_STATUSES,
    _INVALID_ASTRA_VERDICTS,
    _INVALID_JEV_SOURCES,
    _INVALID_JEV_STATUSES,
    _MANUAL_ROUTING_EVENTS,
    _MERGE_TRAIN_ROLE_RE,
    _OBSERVER_EXPECTED_FILENAME,
    _OBSERVER_WITNESSED_FILENAME,
    _OWNER_LEVEL_PRIORITY,
    _PR_FAILING_CONCLUSIONS,
    _PR_FAILING_STATES,
    _PR_PASSING_CONCLUSIONS,
    _PR_PASSING_STATES,
    _PR_TICKET_RE,
    _PYPROJECT_NAME_RE,
    _PYPROJECT_PROJECT_SECTION_RE,
    _PYPROJECT_VERSION_RE,
    _RADAR_ALERTS_FILENAME,
    _REAL_PATH_HOME,
    _RECEIPT_TS_FIELDS,
    _SEMVER_RE,
    _SHOWCASE_STALE_THRESHOLD,
    _TOP_LEVEL_SECTIONS,
    _TOPO_CHILD_COUNT_KEYS,
    _TOPO_CHILD_REF_KEYS,
    _TOPO_COORDINATOR_TIERS,
    _TOPO_NON_BUILDER_ROLES,
    _TOPO_TOUCHED_COUNT_KEYS,
    _TOPO_TOUCHED_LIST_KEYS,
    _TOPO_TS_KEYS,
    _VALID_ASTRA_VERDICTS,
    _VALID_DONE_AUDIT_STATUSES,
    _VALID_JEV_STATUSES,
    _VALID_PORTABLE_ASTRA_MODES,
    _WARNING_SEVERITIES,
    ALARM_REMEDIATION_HINTS,
    BOARD_AUDIT_CACHE_RELPATH,
    BOARD_AUDIT_CACHE_SCHEMA,
    CANONICAL_JEV_LABELS,
    FRACTALPUS_PKG_DIR,
    HEALTH_STATES,
    HIGH_EFFORT_GEARS,
    HUMAN_INTERVENTION_LEDGER,
    JEV_OUTCOMES_FILENAME,
    JEV_THRESHOLDS_FILENAME,
    KNOWN_LIVE_HOOK_KEYS,
    OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED,
    REPO_ROOT,
    SCRIPTS_DIR,
    SEMVER_3_0_0,
    TERMINAL_WITNESS_STAGES,
    _append_jsonl_fsync,
    _atomic_write_json_file,
    _config_candidate_paths,
    _count_non_empty_lines,
    _deep_merge_dict,
    _import_sibling_script,
    _is_cold_day1_repo,
    _load_sibling_loader,
    _parse_any_ts,
    _parse_iso_utc,
    _parse_numeric_ts,
    _read_json_object,
    _read_jsonl_objects,
    _resolve_active_gear,
    _resolve_fractalpus_plugin_dir,
    _resolve_home_dir,
    _run_git,
    _safe_int,
    emit_summary,
    get_remediation_hint,
    load_raw_jev_overlay,
)
from fractalpus.vitals.foom_receipt_compiler import (
    compile_foom_receipt,
)
from fractalpus.vitals.friction_radar import (  # noqa: F401
    _classify_pr_checks,
    _compute_lane_last_activity_ts,
    _detect_starvation_blocker_local,
    _emit_durable_bus_alert,
    _extract_pr_last_activity_ts,
    _extract_rollup_nodes,
    _fetch_failed_log_gh,
    _fetch_open_prs_gh,
    _load_ci_failure_triage,
    _load_shift_cards_for_radar,
    _load_train_state,
    _normalize_match_token,
    _resolve_pr_owner_cid,
    _resolve_role_cids,
    run_friction_radar,
)
from fractalpus.vitals.observer import (  # noqa: F401
    _empty_causal_chain,
    _empty_traffic_counts,
    _normalize_traffic_bucket,
    _observer_key,
    dedup_done_audit_receipts,
    reconcile_observer_events,
    record_eligible_event,
    record_witnessed_event,
)
from fractalpus.vitals.reporting import (  # noqa: F401
    _append_step_summary,
    _escape_md_cell,
    _has_failing_alarm,
    _parse_board_audit_payload,
    check_board_drift,
    compute_baseline_diff,
    filter_report_warnings,
    format_baseline_diff,
    format_vitals_banner,
    format_vitals_json_summary,
    format_vitals_markdown,
    format_vitals_oneline,
    format_vitals_table,
)
from fractalpus.vitals.runner import (
    run_vitals,
)
from fractalpus.vitals.scoreboard_publisher import (
    publish_scoreboard,
)


def _cached_static_vital(
    name: str,
    compute: Callable[[], dict[str, Any]],
    inputs: Callable[[], list[Path] | None],
    root: Path,
    *,
    stat_inputs: Callable[[], list[Path]] | None = None,
    ttl_seconds: float | None = None,
) -> dict[str, Any]:
    """Reuse completed diagnostics only while all their inputs and TTL bucket are unchanged."""
    import hashlib
    import time

    _load_disk_cache, _save_disk_cache = _static_vital_cache_io()

    def fingerprint() -> str | None:
        try:
            paths = inputs()
            if paths is None:
                return None
            digest = hashlib.sha256(str(root.resolve()).encode())
            if ttl_seconds is not None and ttl_seconds > 0:
                bucket = int(time.time() // ttl_seconds)
                digest.update(f"ttl:{ttl_seconds}:{bucket}".encode())
            for path in [Path(__file__), *sorted(paths)]:
                digest.update(os.fsencode(path))
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            if stat_inputs is not None:
                for spath in sorted(stat_inputs()):
                    digest.update(b"\x00stat:")
                    digest.update(os.fsencode(spath))
                    try:
                        st = spath.stat()
                        digest.update(f":{st.st_mtime_ns}:{st.st_size}".encode())
                    except FileNotFoundError:
                        digest.update(b":missing")
            return digest.hexdigest()
        except OSError:
            return None

    key = fingerprint()
    if key is None:
        return compute()
    repo_id = hashlib.sha256(os.fsencode(root.absolute())).hexdigest()[:16]
    slot = f"vitals_{name}_{repo_id}"
    prior = _load_disk_cache(slot)
    cached = prior.get("result")
    reusable = {"ok", "healthy", "advisory"}
    if prior.get("key") == key and isinstance(cached, dict) and cached.get("status") in reusable:
        return {**cached, "cached": True}
    result = compute()
    if result.get("status") in reusable and key == fingerprint():
        _save_disk_cache(slot, {"key": key, "result": result})
    return result


def run_fast_vitals(
    *,
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
    fast_local_only: bool = True,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    plugins_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Run fast local vitals for ``doctor``, skipping heavy full-repo AST walks.

    Skips ``borax_stub_audit`` (~15s full-repo AST scan) and marks it honestly
    as ``status="skipped"`` (``reason="fast_local_only"``) rather than timing
    out or faking a pass. All other real vitals checks execute in parallel.
    """
    import time

    t0 = time.perf_counter()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    ops_dir = root / ".ops"

    overlay = load_raw_jev_overlay(repo_root=root, config_path=config_path)
    jev_raw = overlay.get("jev")
    jev_gates_raw = overlay.get("jev_gates")
    jev_cfg = (
        jev_raw
        if isinstance(jev_raw, Mapping) and jev_raw
        else (jev_gates_raw if isinstance(jev_gates_raw, Mapping) else {})
    )
    cul_cfg = overlay.get("cul") if isinstance(overlay.get("cul"), Mapping) else {}
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    github_cfg = overlay.get("github") if isinstance(overlay.get("github"), Mapping) else {}
    active_gear = _resolve_active_gear(gear_state)

    alarms: list[dict[str, str]] = []
    check_timings_ms: dict[str, float] = {}

    timeout_s = float(os.environ.get("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "4.0"))
    state_lock = threading.Lock()
    results: dict[str, Any] = {}
    errors: dict[str, BaseException] = {}
    starts: dict[str, float] = {}
    threads: dict[str, threading.Thread] = {}

    def _launch(name: str, fn: Any) -> None:
        ts = time.perf_counter()
        with state_lock:
            starts[name] = ts

        def _target() -> None:
            try:
                val = fn()
            except BaseException as exc:  # noqa: BLE001
                with state_lock:
                    errors[name] = exc
            else:
                with state_lock:
                    results[name] = val
            finally:
                elapsed = round((time.perf_counter() - ts) * 1000.0, 3)
                with state_lock:
                    check_timings_ms[name] = elapsed

        t = threading.Thread(target=_target, daemon=True)
        t.start()
        with state_lock:
            threads[name] = t

    deadline = time.monotonic() + timeout_s
    _launch("observer", lambda: reconcile_observer_events(ops_dir=ops_dir))
    _launch("config_keys", lambda: _check_config_keys(jev_cfg, ops_dir=ops_dir))
    _launch("backlog_queue", lambda: _check_backlog_queue(ops_dir, github_cfg))

    def calibration() -> tuple[dict[str, Any], list[dict[str, str]]]:
        # No samples to score. Avoid importing the calibration engine or
        # crediting a close-wave invocation for this read-only doctor check.
        outcomes = ops_dir / JEV_OUTCOMES_FILENAME
        if not outcomes.is_file():
            return {
                "status": "no_opportunity",
                "outcomes_path": str(outcomes),
                "outcomes_exists": False,
                "total_rows": 0,
                "valid_count": 0,
            }, []
        return _check_jev_calibration(ops_dir)

    _launch("jev_calibration", calibration)
    source = Path(__file__).resolve().parent.parent

    def guard_inputs() -> list[Path] | None:
        if not root.is_dir():
            return None
        return [
            source / "fractalpus/vitals/checks_core.py",
            source / "fractalpus/rsi/daemon.py",
            *sorted((source / "fractalpus/rsi_propose_cells").glob("*.py")),
            source / "scripts/rsi_propose.py",
            source / "scripts/ci_router.py",
        ]

    def guard_stat_inputs() -> list[Path]:
        return [ops_dir / "graveyard.jsonl"]

    def hook_inputs() -> list[Path] | None:
        # Installed plugins use a separate resolution path. Inspect those live.
        if plugins_dir is not None or not (root / "hooks").is_dir():
            return None
        return [
            source / "fractalpus/vitals/checks_hygiene.py",
            root / "hooks.json",
            *(root / "hooks").glob("*.py"),
        ]

    _launch(
        "compiled_code_guards",
        lambda: _cached_static_vital(
            "guards",
            lambda: _check_compiled_code_guards(root),
            guard_inputs,
            root,
            stat_inputs=guard_stat_inputs,
            ttl_seconds=_GUARD_CACHE_TTL_SECONDS,
        ),
    )
    _launch("gh_outcomes", lambda: _check_gh_outcomes(root, ops_dir, cul_cfg))
    _launch(
        "plugin_version_drift",
        lambda: check_plugin_version_drift(
            root,
            plugins_dir=plugins_dir,
            fast_local_only=fast_local_only,
        ),
    )
    _launch(
        "compounding_hooks_unwired",
        lambda: _cached_static_vital(
            "hooks", lambda: check_compounding_hooks_unwired(root, plugins_dir=plugins_dir), hook_inputs, root,
        ),
    )
    _launch(
        "organ_activation",
        lambda: _check_organ_activation(root, fast_local_only=fast_local_only),
    )
    _launch(
        "registry_worktree_hygiene",
        lambda: check_registry_worktree_hygiene(root, fast_local_only=fast_local_only),
    )

    # Run topology parallelism concurrently and chain its two dependent probes.
    def _run_topology_and_dependents() -> tuple[dict[str, Any], list[dict[str, str]]]:
        topo_res, topo_al = check_topology_parallelism(
            repo_root=root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            runs_dir=runs_dir,
        )
        if time.monotonic() >= deadline:
            return topo_res, topo_al
        cold_day1_repo = _is_cold_day1_repo(root, ops_dir, topo_res)
        ephemeral_worktree = _is_ephemeral_worktree(root, ops_dir)
        _launch(
            "jev_live",
            lambda: _check_jev_live(
                ops_dir,
                jev_cfg,
                active_gear,
                cold_day1_repo=cold_day1_repo,
                ephemeral_worktree=ephemeral_worktree,
            ),
        )
        _launch(
            "astra_coverage",
            lambda: inspect_astra_coverage(
                root,
                ops_dir,
                active_gear=active_gear,
                overlay=overlay,
                cold_day1_repo=cold_day1_repo,
            ),
        )
        return topo_res, topo_al

    _launch("topology_parallelism", _run_topology_and_dependents)

    joined: set[str] = set()
    while True:
        with state_lock:
            pending = [(name, t) for name, t in threads.items() if name not in joined]
        if not pending:
            break
        for name, t in pending:
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)
            joined.add(name)
            with state_lock:
                if name not in check_timings_ms and name in starts:
                    check_timings_ms[name] = round((time.perf_counter() - starts[name]) * 1000.0, 3)

    with state_lock:
        results_snap = dict(results)
        errors_snap = dict(errors)
        timings_snap = dict(check_timings_ms)

    def _error_check(name: str, exc: BaseException) -> dict[str, Any]:
        return {
            "status": "error",
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "alarms": [
                {
                    "code": "VITALS_CHECK_ERROR",
                    "severity": "warning",
                    "detail": f"Vitals check '{name}' failed ({type(exc).__name__}: {exc}).",
                }
            ],
        }

    def _timeout_check(name: str) -> dict[str, Any]:
        return {
            "status": "TIMED_OUT",
            "ok": False,
            "error": f"{name} timed out after {timeout_s:.1f}s",
            "alarms": [
                {
                    "code": "VITALS_CHECK_TIMED_OUT",
                    "severity": "warning",
                    "detail": f"Vitals check '{name}' timed out after {timeout_s:.1f}s.",
                }
            ],
        }

    def _unpack_pair(name: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
        if name in results_snap:
            return results_snap[name]
        if name in errors_snap:
            fallback = _error_check(name, errors_snap[name])
            return fallback, list(fallback["alarms"])
        fallback = _timeout_check(name)
        return fallback, list(fallback["alarms"])

    def _unpack_dict(name: str) -> dict[str, Any]:
        if name in results_snap:
            return results_snap[name]
        if name in errors_snap:
            return _error_check(name, errors_snap[name])
        return _timeout_check(name)

    def _unpack_topology_dependent(name: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
        if name in results_snap or name in errors_snap:
            return _unpack_pair(name)
        if "topology_parallelism" in errors_snap:
            topo_exc = errors_snap["topology_parallelism"]
            fallback: dict[str, Any] = {
                "status": "skipped",
                "ok": False,
                "reason": "dependency_failed",
                "dependency": "topology_parallelism",
                "error": (
                    f"Skipped {name}: dependency topology_parallelism failed "
                    f"({type(topo_exc).__name__}: {topo_exc})"
                ),
                "alarms": [
                    {
                        "code": "VITALS_DEPENDENCY_FAILED",
                        "severity": "warning",
                        "detail": (
                            f"Vitals check '{name}' skipped because dependency "
                            f"'topology_parallelism' failed ({type(topo_exc).__name__}: {topo_exc})."
                        ),
                    }
                ],
            }
            return fallback, list(fallback["alarms"])
        return _unpack_pair(name)

    topo_check, topo_alarms = _unpack_pair("topology_parallelism")
    alarms.extend(topo_alarms)
    config_keys_check, config_keys_alarms = _unpack_pair("config_keys")
    alarms.extend(config_keys_alarms)
    jev_live_check, jev_live_alarms = _unpack_topology_dependent("jev_live")
    alarms.extend(jev_live_alarms)
    showcase_check: dict[str, Any] = {"status": "skipped", "reason": "fast_local_only"}
    backlog_check, backlog_alarms = _unpack_pair("backlog_queue")
    alarms.extend(backlog_alarms)
    jev_calibration_check, jev_calibration_alarms = _unpack_pair("jev_calibration")
    alarms.extend(jev_calibration_alarms)
    compiled_guards_check = _unpack_dict("compiled_code_guards")
    alarms.extend(compiled_guards_check.get("alarms", []))
    gh_check, gh_alarms = _unpack_pair("gh_outcomes")
    if "gh_outcomes" not in results_snap:
        gh_check.setdefault("gh_outcomes_count", 0)
        gh_check.setdefault("gh_task_success_rate", None)
        gh_check.setdefault("gh_action_latency_ms_p50", None)
        gh_check.setdefault("gh_dirty_rect_hit_rate", None)
        gh_check.setdefault("gh_preemption_count", 0)
        gh_check.setdefault("gh_abstention_rate", None)
    alarms.extend(gh_alarms)
    plugin_version_check = _unpack_dict("plugin_version_drift")
    alarms.extend(plugin_version_check.get("alarms", []))
    compounding_hooks_check = _unpack_dict("compounding_hooks_unwired")
    alarms.extend(compounding_hooks_check.get("alarms", []))
    borax_stub_audit_check: dict[str, Any] = {
        "status": "skipped",
        "reason": "fast_local_only",
        "detail": "Skipped full-repo AST walk in fast doctor mode; run scripts/org_vitals.py for full scan.",
    }
    organ_activation_check, organ_activation_alarms = _unpack_pair("organ_activation")
    alarms.extend(organ_activation_alarms)
    hygiene_check = _unpack_dict("registry_worktree_hygiene")
    alarms.extend(hygiene_check.get("alarms", []))
    astra_coverage_check, astra_coverage_alarms = _unpack_topology_dependent("astra_coverage")
    alarms.extend(astra_coverage_alarms)
    if "observer" in results_snap:
        observer = results_snap["observer"]
    elif "observer" in errors_snap:
        observer = {
            "health_state": "telemetry_unknown",
            "missed_count": 0,
            "causal_chain": [],
            "traffic_counts": {},
            "status": "error",
            "error": f"{type(errors_snap['observer']).__name__}: {errors_snap['observer']}",
        }
    else:
        observer = {
            "health_state": "telemetry_unknown",
            "missed_count": 0,
            "causal_chain": [],
            "traffic_counts": {},
            "status": "TIMED_OUT",
            "error": f"observer timed out after {timeout_s:.1f}s",
        }
    if observer["health_state"] == "degraded" and observer["missed_count"] > 0:
        alarms.append(
            {
                "code": "OBSERVER_MISSED_EVENT",
                "severity": "alarm",
                "detail": (
                    f"{observer['missed_count']} expected observer event(s) passed deadline "
                    f"without independent witness."
                ),
            }
        )
    elif observer["health_state"] == "telemetry_unknown":
        alarms.append(
            {
                "code": "TELEMETRY_UNKNOWN",
                "severity": "warning",
                "detail": "Upstream observer heartbeat is missing or stale; telemetry state unknown.",
            }
        )

    health_state = _derive_health_state(
        jev_cfg=jev_cfg,
        jev_live_check=jev_live_check,
        astra_check=astra_coverage_check,
        config_keys_check=config_keys_check,
        observer=observer,
        topology_check=topo_check,
        gh_check=gh_check,
    )
    remediation_hints: dict[str, str] = {}
    enriched_alarms: list[dict[str, str]] = []
    for item in alarms:
        alarm_copy = dict(item)
        code = str(alarm_copy.get("code", "")).strip()
        hint = str(alarm_copy.get("remediation") or get_remediation_hint(code)).strip()
        if hint:
            alarm_copy["remediation"] = hint
            if code and code not in remediation_hints:
                remediation_hints[code] = hint
        enriched_alarms.append(alarm_copy)
    alarms = enriched_alarms
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "status": "alarm" if _has_failing_alarm(alarms) else "ok",
        "health_state": health_state,
        "alarms": alarms,
        "remediation_hints": dict(sorted(remediation_hints.items())),
        "checks": {
            "jev_live": jev_live_check,
            "jev_calibration": jev_calibration_check,
            "config_keys": config_keys_check,
            "showcase_sync": showcase_check,
            "backlog_queue": backlog_check,
            "compiled_code_guards": compiled_guards_check,
            "topology_parallelism": topo_check,
            "gh_outcomes": gh_check,
            "plugin_version_drift": plugin_version_check,
            "compounding_hooks_unwired": compounding_hooks_check,
            "borax_stub_audit": borax_stub_audit_check,
            "organ_activation": organ_activation_check,
            "registry_worktree_hygiene": hygiene_check,
            "astra_coverage": astra_coverage_check,
        },
        "jev_calibration": jev_calibration_check,
        "borax_stub_audit": borax_stub_audit_check,
        "organ_activation": organ_activation_check,
        "ghost_hands": gh_check,
        "gh_outcomes_count": gh_check.get("gh_outcomes_count", 0),
        "gh_task_success_rate": gh_check.get("gh_task_success_rate"),
        "gh_action_latency_ms_p50": gh_check.get("gh_action_latency_ms_p50"),
        "gh_dirty_rect_hit_rate": gh_check.get("gh_dirty_rect_hit_rate"),
        "gh_preemption_count": gh_check.get("gh_preemption_count", 0),
        "gh_abstention_rate": gh_check.get("gh_abstention_rate"),
        "causal_chain": observer["causal_chain"],
        "traffic_counts": observer["traffic_counts"],
        "observer": observer,
        "intervention_ledger_count": len(HUMAN_INTERVENTION_LEDGER),
        "check_timings_ms": timings_snap,
        "elapsed_ms": elapsed_ms,
        "fast_local_only": True,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="org_vitals.py",
        description="Meta-RSI organizational vitals and anti-dormancy checker.",
    )
    parser.add_argument(
        "--assert-live",
        action="store_true",
        help="Exit 1 if any non-advisory vitals alarm is present.",
    )
    parser.add_argument(
        "--fail-on-alarm",
        action="store_true",
        help="Exit 2 if any vitals alarm is present (0 when healthy).",
    )
    parser.add_argument(
        "--strict-advisory",
        action="store_true",
        help="With --assert-live, also treat advisory findings as failures.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full structured JSON report to stdout.",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Emit a compact deterministic JSON KPI summary for shift handoffs.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "markdown", "table", "oneline"),
        default=None,
        help="Output format (text, json, markdown, table, or oneline). Defaults to text (or json if --json is set).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Target repository root to inspect (defaults to cwd).",
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help="Explicit JSON config file path (overrides default overlay search).",
    )
    parser.add_argument(
        "--plugins-dir",
        dest="plugins_dir",
        default=None,
        help="Explicit plugins directory (parent containing fractalpus/ or plugin root); disables fallback to ~/.gemini/config/plugins/fractalpus.",
    )
    parser.add_argument(
        "--only-warnings",
        action="store_true",
        help="Filter displayed output to warning/alarm/error/critical/degraded entries only (does not alter exit-code gates).",
    )
    parser.add_argument(
        "--step-summary",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Append Markdown vitals summary to PATH (default: GITHUB_STEP_SUMMARY env var; clean no-op if unset/empty).",
    )
    parser.add_argument(
        "--baseline-diff",
        default=None,
        metavar="PATH",
        help="Compare current vitals against a baseline JSON report at PATH.",
    )
    parser.add_argument(
        "--check-board",
        action="store_true",
        help="Run board audit, update .ops/board_audit_cache.json, and report stale/starved drift alarms.",
    )
    parser.add_argument(
        "--friction-radar",
        action="store_true",
        help="Run the 4-class Friction Radar (RED_PR_STALLED, GREEN_PR_STARVED, STALLED_LANE_OR_SNIPER, REPEATED_FAILURE_FAMILY).",
    )
    parser.add_argument(
        "--prs-json",
        default=None,
        metavar="PATH",
        help="Load open PR fixtures from a JSON file (list or {'prs': [...]}) for --friction-radar.",
    )
    parser.add_argument(
        "--friction-live",
        action="store_true",
        help="Fetch open PRs live via `gh pr list` during --friction-radar.",
    )
    parser.add_argument(
        "--no-emit-alerts",
        action="store_true",
        help="Suppress durable bus inbox alert emission during --friction-radar.",
    )
    parser.add_argument(
        "--red-pr-threshold",
        type=float,
        default=120.0,
        help="Age threshold in seconds for RED_PR_STALLED (default: 120.0).",
    )
    parser.add_argument(
        "--green-pr-threshold",
        type=float,
        default=300.0,
        help="Age threshold in seconds for GREEN_PR_STARVED (default: 300.0).",
    )
    parser.add_argument(
        "--lane-stall-threshold",
        type=float,
        default=300.0,
        help="Idle threshold in seconds for STALLED_LANE_OR_SNIPER (default: 300.0).",
    )
    parser.add_argument(
        "--family-threshold",
        type=int,
        default=2,
        help="Minimum recurrence count for REPEATED_FAILURE_FAMILY (default: 2).",
    )
    parser.add_argument(
        "--publish-scoreboard",
        action="store_true",
        help="Regenerate live .ops/SCOREBOARD.md from real .ops/ ledgers.",
    )
    parser.add_argument(
        "--scoreboard-out",
        default=None,
        metavar="PATH",
        help="Override output path for --publish-scoreboard (default: <repo>/.ops/SCOREBOARD.md).",
    )
    parser.add_argument(
        "--compile-foom-receipt",
        action="store_true",
        help="Compile honest FOOM_RECEIPT.md and foom_scorecard.html from real .ops/ ledgers.",
    )
    parser.add_argument(
        "--foom-md-out",
        default=None,
        metavar="PATH",
        help="Override output path for FOOM_RECEIPT.md (default: <repo>/.ops/FOOM_RECEIPT.md).",
    )
    parser.add_argument(
        "--foom-html-out",
        default=None,
        metavar="PATH",
        help="Override output path for foom_scorecard.html (default: <repo>/.ops/foom_scorecard.html).",
    )
    parser.add_argument(
        "--foom-receipt",
        action="append",
        default=None,
        metavar="PATH",
        help="Sealed receipt JSON path to verify fail-closed during --compile-foom-receipt (repeatable).",
    )
    parser.add_argument(
        "--expected-head-sha",
        default=None,
        metavar="SHA",
        help="Expected HEAD SHA for scoreboard metadata and fail-closed FOOM receipt verification.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Exit codes: 0 ok/inspection, 1 --assert-live alarm, 2 --fail-on-alarm or invalid args."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    baseline: dict[str, Any] | None = None
    if args.baseline_diff is not None:
        baseline = _read_json_object(Path(args.baseline_diff))
        if baseline is None:
            print(
                f"org_vitals: error: unable to read baseline JSON object from {args.baseline_diff}",
                file=sys.stderr,
            )
            return 2

    report = run_vitals(
        repo_root=args.repo_root,
        config_path=args.config_path,
        fast_local_only=False,
        plugins_dir=args.plugins_dir,
    )

    if args.publish_scoreboard:
        scoreboard_res = publish_scoreboard(
            repo_root=args.repo_root,
            out_path=args.scoreboard_out,
            head_sha=args.expected_head_sha,
        )
        report["scoreboard"] = scoreboard_res

    if args.compile_foom_receipt:
        try:
            foom_res = compile_foom_receipt(
                repo_root=args.repo_root,
                out_md=args.foom_md_out,
                out_html=args.foom_html_out,
                receipt_paths=args.foom_receipt,
                expected_head_sha=args.expected_head_sha,
            )
        except ValueError as exc:
            print(
                f"org_vitals: error: FOOM receipt compilation rejected: {exc}",
                file=sys.stderr,
            )
            return 2
        report["foom_receipt"] = foom_res

    if args.check_board:
        drift = check_board_drift(args.repo_root or Path.cwd(), run_audit=True)
        report["board_drift"] = drift
        drift_alarms = drift.get("alarms")
        if isinstance(drift_alarms, list) and drift_alarms:
            existing_alarms = report.get("alarms")
            if isinstance(existing_alarms, list):
                existing_alarms.extend(drift_alarms)
            else:
                report["alarms"] = list(drift_alarms)

    if args.friction_radar:
        loaded_prs: list[dict[str, Any]] | None = None
        if args.prs_json is not None:
            prs_path = Path(args.prs_json)
            try:
                raw_prs = json.loads(prs_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, TypeError):
                print(
                    f"org_vitals: error: unable to read PRs JSON from {args.prs_json}",
                    file=sys.stderr,
                )
                return 2
            if isinstance(raw_prs, list):
                loaded_prs = [dict(p) for p in raw_prs if isinstance(p, Mapping)]
            elif isinstance(raw_prs, Mapping) and isinstance(raw_prs.get("prs"), list):
                loaded_prs = [dict(p) for p in raw_prs["prs"] if isinstance(p, Mapping)]
            else:
                print(
                    f"org_vitals: error: expected JSON list or {{'prs': [...]}} in {args.prs_json}",
                    file=sys.stderr,
                )
                return 2
        fetch_live = False if loaded_prs is not None else bool(args.friction_live or not args.prs_json)
        radar = run_friction_radar(
            repo_root=args.repo_root,
            prs=loaded_prs,
            fetch_live_prs=fetch_live,
            emit_alerts=not args.no_emit_alerts,
            red_pr_threshold_s=args.red_pr_threshold,
            green_pr_threshold_s=args.green_pr_threshold,
            lane_stall_threshold_s=args.lane_stall_threshold,
            family_threshold=args.family_threshold,
        )
        report["friction_radar"] = radar
        radar_alarms = radar.get("alarms")
        if isinstance(radar_alarms, list) and radar_alarms:
            existing_alarms = report.get("alarms")
            if isinstance(existing_alarms, list):
                existing_alarms.extend(radar_alarms)
            else:
                report["alarms"] = list(radar_alarms)
        all_alarms = report.get("alarms") if isinstance(report.get("alarms"), list) else []
        report["status"] = "alarm" if all_alarms else "ok"
        hints = dict(report.get("remediation_hints") or {})
        for alarm_item in all_alarms:
            if not isinstance(alarm_item, Mapping):
                continue
            code = str(alarm_item.get("code") or "").strip()
            hint = str(alarm_item.get("remediation") or get_remediation_hint(code)).strip()
            if code and hint and code not in hints:
                hints[code] = hint
        report["remediation_hints"] = dict(sorted(hints.items()))

    baseline_diff = (
        compute_baseline_diff(report, baseline) if baseline is not None else None
    )

    display_report = filter_report_warnings(report) if args.only_warnings else report

    if args.summary:
        if args.json or args.json_summary or args.format == "json":
            summary = dict(format_vitals_json_summary(display_report))
            if baseline_diff is not None:
                summary["baseline_diff"] = baseline_diff
            emit_summary(summary)
        else:
            print(format_vitals_oneline(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
    elif args.json_summary:
        summary = dict(format_vitals_json_summary(display_report))
        if baseline_diff is not None:
            summary["baseline_diff"] = baseline_diff
        print(json.dumps(summary, sort_keys=True))
    else:
        output_format = "json" if args.json else (args.format or "text")
        if output_format == "json":
            payload = dict(display_report)
            if baseline_diff is not None:
                payload["baseline_diff"] = baseline_diff
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif output_format == "markdown":
            print(format_vitals_markdown(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        elif output_format == "table":
            print(format_vitals_table(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        elif output_format == "oneline":
            print(format_vitals_oneline(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        else:
            banner = format_vitals_banner(display_report)
            if banner:
                print(banner)
            else:
                print("META-RSI VITALS: OK (no alarms)")
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))

    if args.step_summary is not None:
        if args.step_summary == "":
            env_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            summary_path = Path(env_path) if env_path else None
        else:
            summary_path = Path(args.step_summary)
        if summary_path is not None:
            _append_step_summary(summary_path, format_vitals_markdown(display_report))

    if args.fail_on_alarm:
        raw_alarms = report.get("alarms")
        alarm_list = raw_alarms if isinstance(raw_alarms, list) else []
        if len(alarm_list) > 0:
            return 2

    if args.assert_live and _has_failing_alarm(
        report.get("alarms"),
        strict_advisory=bool(args.strict_advisory),
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
