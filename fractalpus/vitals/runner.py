"""Orchestration entry point (run_vitals) aggregating all vitals checks."""

from __future__ import annotations

import os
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
    _check_cul_outcomes,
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
    cul_cfg = overlay.get("cul") if isinstance(overlay.get("cul"), Mapping) else {}
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    github_cfg = overlay.get("github") if isinstance(overlay.get("github"), Mapping) else {}

    active_gear = _resolve_active_gear(gear_state)

    alarms: list[dict[str, str]] = []

    topo_check, topo_alarms = check_topology_parallelism(
        repo_root=root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        runs_dir=runs_dir,
    )
    alarms.extend(topo_alarms)
    cold_day1_repo = _is_cold_day1_repo(root, ops_dir, topo_check)

    config_keys_check, config_keys_alarms = _check_config_keys(jev_cfg, ops_dir=ops_dir)
    alarms.extend(config_keys_alarms)

    ephemeral_worktree = _is_ephemeral_worktree(root, ops_dir)
    jev_live_check, jev_live_alarms = _check_jev_live(
        ops_dir,
        jev_cfg,
        active_gear,
        cold_day1_repo=cold_day1_repo,
        ephemeral_worktree=ephemeral_worktree,
    )
    alarms.extend(jev_live_alarms)

    showcase_check, showcase_alarms = _check_showcase_sync(root, fast_local_only=fast_local_only)
    alarms.extend(showcase_alarms)

    backlog_check, backlog_alarms = _check_backlog_queue(ops_dir, github_cfg)
    alarms.extend(backlog_alarms)

    jev_calibration_check, jev_calibration_alarms = _check_jev_calibration(ops_dir)
    alarms.extend(jev_calibration_alarms)

    compiled_guards_check = _check_compiled_code_guards(root)

    cul_check, cul_alarms = _check_cul_outcomes(root, ops_dir, cul_cfg)
    alarms.extend(cul_alarms)

    plugin_version_check = check_plugin_version_drift(
        root,
        plugins_dir=plugins_dir,
        fast_local_only=fast_local_only,
    )
    alarms.extend(plugin_version_check.get("alarms", []))

    compounding_hooks_check = check_compounding_hooks_unwired(root, plugins_dir=plugins_dir)
    alarms.extend(compounding_hooks_check.get("alarms", []))

    borax_stub_audit_check, borax_stub_alarms = _check_borax_stub_audit(root)
    alarms.extend(borax_stub_alarms)

    organ_activation_check, organ_activation_alarms = _check_organ_activation(
        root,
        fast_local_only=fast_local_only,
    )
    alarms.extend(organ_activation_alarms)

    hygiene_check = check_registry_worktree_hygiene(
        root,
        fast_local_only=fast_local_only,
    )
    alarms.extend(hygiene_check.get("alarms", []))

    astra_coverage_check, astra_coverage_alarms = inspect_astra_coverage(
        root,
        ops_dir,
        active_gear=active_gear,
        overlay=overlay,
        cold_day1_repo=cold_day1_repo,
    )
    alarms.extend(astra_coverage_alarms)

    observer = reconcile_observer_events(ops_dir=ops_dir)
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
        friction_radar_report = run_friction_radar(
            repo_root=root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            fetch_live_prs=False,
            emit_alerts=False,
        )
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
        cul_check=cul_check,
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
            "cul_outcomes": cul_check,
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
        "cul": cul_check,
        "cul_outcomes_count": cul_check["cul_outcomes_count"],
        "cul_task_success_rate": cul_check["cul_task_success_rate"],
        "cul_action_latency_ms_p50": cul_check["cul_action_latency_ms_p50"],
        "cul_dirty_rect_hit_rate": cul_check["cul_dirty_rect_hit_rate"],
        "cul_preemption_count": cul_check["cul_preemption_count"],
        "cul_abstention_rate": cul_check["cul_abstention_rate"],
        "causal_chain": observer["causal_chain"],
        "traffic_counts": observer["traffic_counts"],
        "observer": observer,
        "intervention_ledger_count": len(HUMAN_INTERVENTION_LEDGER),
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
