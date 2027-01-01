"""Orchestration entry point (run_vitals) aggregating all vitals checks."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.vitals.calibration import (
    _check_jev_calibration,
)
from fractalpus.vitals.checks_astra import (
    _is_ephemeral_worktree,
    inspect_astra_coverage,
)
from fractalpus.vitals.checks_core import (
    _check_backlog_queue,
    _check_borax_stub_audit,
    _check_compiled_code_guards,
    _check_config_keys,
    _check_gh_outcomes,
    _check_jev_live,
    _check_showcase_sync,
)
from fractalpus.vitals.checks_hygiene import (
    _check_organ_activation,
    _derive_health_state,
    check_compounding_hooks_unwired,
    check_plugin_version_drift,
    check_registry_worktree_hygiene,
)
from fractalpus.vitals.checks_topology import (
    check_topology_parallelism,
)
from fractalpus.vitals.common import (
    HUMAN_INTERVENTION_LEDGER,
    _is_cold_day1_repo,
    _resolve_active_gear,
    _safe_int,
    get_remediation_hint,
    load_raw_jev_overlay,
)
from fractalpus.vitals.friction_radar import (
    _load_ci_failure_triage,
    run_friction_radar,
)
from fractalpus.vitals.observer import (
    reconcile_observer_events,
)
from fractalpus.vitals.reporting import (
    _has_failing_alarm,
)

def run_vitals(
    *,
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
    fast_local_only: bool = False,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    include_friction_radar: bool = False,
) -> dict[str, Any]:
    """Run all Meta-RSI vitals checks and return a structured report dict."""
    t0 = time.perf_counter()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    ops_dir = root / ".ops"

    overlay = load_raw_jev_overlay(repo_root=root, config_path=config_path)
    jev_raw = overlay.get("jev")
    jev_gates_raw = overlay.get("jev_gates")
    if isinstance(jev_raw, Mapping) and jev_raw:
        jev_cfg = jev_raw
    elif isinstance(jev_gates_raw, Mapping):
        jev_cfg = jev_gates_raw
    else:
        jev_cfg = {}
    gh_cfg = (
        overlay.get("ghost_hands")
        if isinstance(overlay.get("ghost_hands"), Mapping)
        else (overlay.get("ghost_hands") if isinstance(overlay.get("ghost_hands"), Mapping) else {})
    )
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    github_cfg = overlay.get("github") if isinstance(overlay.get("github"), Mapping) else {}

    active_gear = _resolve_active_gear(gear_state)

    alarms: list[dict[str, str]] = []
    check_timings_ms: dict[str, float] = {}

    _t_topo = time.perf_counter()
    topo_check, topo_alarms = check_topology_parallelism(
        repo_root=root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        runs_dir=runs_dir,
    )
    check_timings_ms["topology_parallelism"] = round((time.perf_counter() - _t_topo) * 1000.0, 3)
    alarms.extend(topo_alarms)
    cold_day1_repo = _is_cold_day1_repo(root, ops_dir, topo_check)
    ephemeral_worktree = _is_ephemeral_worktree(root, ops_dir)

    check_timeout_s = float(os.environ.get("FRACTALPUS_VITALS_CHECK_TIMEOUT_S", "15.0"))
    results: dict[str, Any] = {}
    errors: dict[str, BaseException] = {}
    starts: dict[str, float] = {}
    threads: dict[str, threading.Thread] = {}

    def _launch(name: str, fn: Any) -> None:
        ts = time.perf_counter()
        starts[name] = ts

        def _target() -> None:
            try:
                results[name] = fn()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc
            finally:
                check_timings_ms[name] = round((time.perf_counter() - ts) * 1000.0, 3)

        t = threading.Thread(target=_target, daemon=True)
        t.start()
        threads[name] = t

    _launch("config_keys", lambda: _check_config_keys(jev_cfg, ops_dir=ops_dir))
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
    _launch("showcase_sync", lambda: _check_showcase_sync(root, fast_local_only=fast_local_only))
    _launch("backlog_queue", lambda: _check_backlog_queue(ops_dir, github_cfg))
    _launch("jev_calibration", lambda: _check_jev_calibration(ops_dir))
    _launch("compiled_code_guards", lambda: _check_compiled_code_guards(root))
    _launch("gh_outcomes", lambda: _check_gh_outcomes(root, ops_dir, gh_cfg))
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
        lambda: check_compounding_hooks_unwired(root, plugins_dir=plugins_dir),
    )
    _launch("borax_stub_audit", lambda: _check_borax_stub_audit(root))
    _launch(
        "organ_activation",
        lambda: _check_organ_activation(root, fast_local_only=fast_local_only),
    )
    _launch(
        "registry_worktree_hygiene",
        lambda: check_registry_worktree_hygiene(root, fast_local_only=fast_local_only),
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
    _launch("observer", lambda: reconcile_observer_events(ops_dir=ops_dir))

    deadline = time.monotonic() + check_timeout_s
    check_order = (
        "config_keys",
        "jev_live",
        "showcase_sync",
        "backlog_queue",
        "jev_calibration",
        "compiled_code_guards",
        "gh_outcomes",
        "plugin_version_drift",
        "compounding_hooks_unwired",
        "borax_stub_audit",
        "organ_activation",
        "registry_worktree_hygiene",
        "astra_coverage",
        "observer",
    )
    for name in check_order:
        rem = max(0.0, deadline - time.monotonic())
        threads[name].join(timeout=rem)
        if name not in check_timings_ms and name in starts:
            check_timings_ms[name] = round((time.perf_counter() - starts[name]) * 1000.0, 3)

    for name in check_order:
        if name in errors:
            raise errors[name]

    def _timeout_check(name: str) -> dict[str, Any]:
        elapsed_ms = check_timings_ms.get(name)
        elapsed_str = (
            f" (elapsed {elapsed_ms / 1000.0:.2f}s / {elapsed_ms:.0f}ms)"
            if isinstance(elapsed_ms, (int, float))
            else ""
        )
        return {
            "status": "TIMED_OUT",
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "error": f"{name} timed out after {check_timeout_s:.1f}s{elapsed_str}",
            "alarms": [
                {
                    "code": "VITALS_CHECK_TIMED_OUT",
                    "severity": "warning",
                    "detail": (
                        f"Vitals check '{name}' timed out after {check_timeout_s:.1f}s"
                        f"{elapsed_str}."
                    ),
                }
            ],
        }

    def _unpack_pair(name: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
        if name in results:
            return results[name]
        fallback = _timeout_check(name)
        return fallback, list(fallback["alarms"])

    def _unpack_dict(name: str) -> dict[str, Any]:
        return results[name] if name in results else _timeout_check(name)

    config_keys_check, config_keys_alarms = _unpack_pair("config_keys")
    alarms.extend(config_keys_alarms)

    jev_live_check, jev_live_alarms = _unpack_pair("jev_live")
    alarms.extend(jev_live_alarms)

    showcase_check, showcase_alarms = _unpack_pair("showcase_sync")
    alarms.extend(showcase_alarms)

    backlog_check, backlog_alarms = _unpack_pair("backlog_queue")
    alarms.extend(backlog_alarms)

    jev_calibration_check, jev_calibration_alarms = _unpack_pair("jev_calibration")
    alarms.extend(jev_calibration_alarms)

    compiled_guards_check = _unpack_dict("compiled_code_guards")

    gh_check, gh_alarms = _unpack_pair("gh_outcomes")
    if "gh_outcomes" not in results:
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

    borax_stub_audit_check, borax_stub_alarms = _unpack_pair("borax_stub_audit")
    alarms.extend(borax_stub_alarms)

    organ_activation_check, organ_activation_alarms = _unpack_pair("organ_activation")
    alarms.extend(organ_activation_alarms)

    hygiene_check = _unpack_dict("registry_worktree_hygiene")
    alarms.extend(hygiene_check.get("alarms", []))

    astra_coverage_check, astra_coverage_alarms = _unpack_pair("astra_coverage")
    alarms.extend(astra_coverage_alarms)

    if "observer" in results:
        observer = results["observer"]
    else:
        obs_elapsed_ms = check_timings_ms.get("observer")
        obs_elapsed_str = (
            f" (elapsed {obs_elapsed_ms / 1000.0:.2f}s / {obs_elapsed_ms:.0f}ms)"
            if isinstance(obs_elapsed_ms, (int, float))
            else ""
        )
        observer = {
            "health_state": "telemetry_unknown",
            "missed_count": 0,
            "causal_chain": [],
            "traffic_counts": {},
            "status": "TIMED_OUT",
            "elapsed_ms": obs_elapsed_ms,
            "error": f"observer timed out after {check_timeout_s:.1f}s{obs_elapsed_str}",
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

    friction_radar_report: dict[str, Any] | None = None
    if include_friction_radar:
        _t_fr = time.perf_counter()
        friction_radar_report = run_friction_radar(
            repo_root=root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            fetch_live_prs=False,
            emit_alerts=False,
        )
        check_timings_ms["friction_radar"] = round((time.perf_counter() - _t_fr) * 1000.0, 3)
        alarms.extend(friction_radar_report.get("alarms", []))
    elif (ops_dir / "friction_families.jsonl").is_file():
        triage_mod = _load_ci_failure_triage()
        synth_fn = (
            getattr(triage_mod, "synthesize_systemic_cure_proposals", None)
            if triage_mod is not None
            else None
        )
        if callable(synth_fn):
            proposals = synth_fn(root)
            if isinstance(proposals, Sequence):
                for prop in proposals:
                    if not isinstance(prop, Mapping):
                        continue
                    fid = str(prop.get("family_id") or "unknown_failure").strip()
                    occ = _safe_int(prop.get("occurrence_count")) or 0
                    alarms.append(
                        {
                            "code": "REPEATED_FAILURE_FAMILY",
                            "severity": "alarm",
                            "detail": (
                                f"REPEATED_FAILURE_FAMILY: family '{fid}' recurred "
                                f"{occ} time(s); systemic cure needed."
                            ),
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

    pre_emit_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    report: dict[str, Any] = {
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
        "gh_outcomes_count": gh_check["gh_outcomes_count"],
        "gh_task_success_rate": gh_check["gh_task_success_rate"],
        "gh_action_latency_ms_p50": gh_check["gh_action_latency_ms_p50"],
        "gh_dirty_rect_hit_rate": gh_check["gh_dirty_rect_hit_rate"],
        "gh_preemption_count": gh_check["gh_preemption_count"],
        "gh_abstention_rate": gh_check["gh_abstention_rate"],
        "causal_chain": observer["causal_chain"],
        "traffic_counts": observer["traffic_counts"],
        "observer": observer,
        "intervention_ledger_count": len(HUMAN_INTERVENTION_LEDGER),
        "check_timings_ms": check_timings_ms,
        "elapsed_ms": pre_emit_ms,
    }
    if friction_radar_report is not None:
        report["friction_radar"] = friction_radar_report
    if ops_dir.is_dir() or os.environ.get("FRACTALPUS_OPS_DIR"):
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
            record_organ_activation(
                "fractalpus.vitals.runner",
                phase="session_start",
                invoked=True,
                effective=True,
                provenance="live_execution",
                ops_dir=eff_ops,
                latency_ms=pre_emit_ms,
                detail={
                    "surface": "session_start",
                    "event": "vitals.runner.completed",
                    "fast_local_only": fast_local_only,
                    "status": report["status"],
                    "health_state": health_state,
                    "elapsed_ms": pre_emit_ms,
                },
                decision_contract={
                    "schema_version": "DecisionContractV1",
                    "default_on": True,
                    "activation_mechanism": "session_start",
                    "producer_id": "fractalpus.vitals.runner",
                    "consumer_id": "fractalpus.cli.vitals",
                },
                decision_effect={
                    "schema_version": "DecisionEffectV1",
                    "claimed_state": "EFFECTIVE",
                    "behavioral_delta": (
                        f"vitals_status={report['status']};health_state={health_state};"
                        f"alarms={len(alarms)}"
                    ),
                },
            )
        except Exception:
            pass
    report["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return report
