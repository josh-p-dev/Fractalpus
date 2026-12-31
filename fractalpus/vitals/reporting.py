"""Vitals report filtering, formatting (text/md/table/oneline/json), baseline diff, and board drift."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.vitals.common import (
    _ADVISORY_SEVERITY,
    _WARNING_SEVERITIES,
    BOARD_AUDIT_CACHE_RELPATH,
    BOARD_AUDIT_CACHE_SCHEMA,
    SCRIPTS_DIR,
    _read_json_object,
    get_remediation_hint,
)
from fractalpus.vitals.degraded_organs_drilldown import (
    collect_degraded_organs_drilldown,
    format_degraded_organs_plain,
)


def _emit_reporting_telemetry(
    *,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    is_effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    ops_dir: Path | str | None = None,
    extra_detail: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit fail-open 4-gate DecisionContractV1/DecisionEffectV1 telemetry."""
    if not (
        os.environ.get("FRACTALPUS_OPS_DIR")
        or (ops_dir is not None and Path(ops_dir).is_dir())
    ):
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.vitals.reporting"
        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        effective_flag = bool(is_effective)
        return record_organ_activation(
            organ_id,
            phase=f"session_start:{event}",
            invoked=True,
            effective=effective_flag,
            provenance="live_execution",
            ops_dir=eff_ops,
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": consumer_id,
                "activation_mechanism": activation_mechanism,
                "default_on": True,
                "activation_mode": "default_on",
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if effective_flag else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": effective_flag,
                    "before": before,
                    "after": after,
                    "receipt_id": receipt_id,
                },
            },
            detail={
                "surface": "session_start",
                "event": event,
                **(extra_detail or {}),
            },
        )
    except Exception:  # noqa: BLE001
        return None


def _has_failing_alarm(alarms: Any, *, strict_advisory: bool = False) -> bool:
    """Return True if ``alarms`` contains a gate-failing entry."""
    if not isinstance(alarms, list):
        return False
    for item in alarms:
        if not isinstance(item, Mapping):
            continue
        severity = str(item.get("severity", "warning")).strip().lower()
        if strict_advisory or severity != _ADVISORY_SEVERITY:
            return True
    return False


def filter_report_warnings(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``report`` keeping only warning/degraded/alarm entries."""
    filtered_report = dict(report)
    raw_alarms = report.get("alarms")
    alarms = raw_alarms if isinstance(raw_alarms, list) else []
    filtered_alarms = [
        item
        for item in alarms
        if isinstance(item, Mapping)
        and str(item.get("severity", "warning")).strip().lower() in _WARNING_SEVERITIES
    ]
    filtered_codes = {
        str(item.get("code", "")).strip()
        for item in filtered_alarms
        if str(item.get("code", "")).strip()
    }
    raw_hints = report.get("remediation_hints")
    if isinstance(raw_hints, Mapping):
        filtered_hints = {
            k: v
            for k, v in raw_hints.items()
            if str(k).strip() in filtered_codes
        }
    else:
        filtered_hints = {}

    filtered_report["alarms"] = filtered_alarms
    filtered_report["remediation_hints"] = filtered_hints
    filtered_report["status"] = "alarm" if filtered_alarms else "ok"
    return filtered_report


def _fmt_proof_val(value: Any) -> str:
    if value is None or value == "":
        return "UNMEASURED"
    return str(value)


def extract_compounding_proof_summary(
    report: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Extract a compact redacted 4-axis compounding proof summary, or ``None``.

    Returns ``None`` when neither ``report["compounding_proof"]`` nor ``ops_dir``
    is provided so callers passing minimal reports experience zero output drift.
    """
    raw_proof: Mapping[str, Any] | None = None
    candidate = report.get("compounding_proof")
    if isinstance(candidate, Mapping):
        raw_proof = candidate
        try:
            from fractalpus.vitals.scoreboard_publisher import redact_public_payload

            redacted = redact_public_payload(dict(candidate))
            if isinstance(redacted, Mapping):
                raw_proof = redacted
        except (ImportError, AttributeError, OSError, ValueError, TypeError, RuntimeError):
            raw_proof = candidate
    elif ops_dir is not None:
        try:
            from fractalpus.vitals.scoreboard_publisher import (
                build_compounding_proof_payload,
            )

            built = build_compounding_proof_payload(ops_dir, redact=True)
            if isinstance(built, Mapping):
                raw_proof = built
        except (ImportError, AttributeError, OSError, ValueError, TypeError, RuntimeError):
            return None

    if raw_proof is None:
        return None

    axes = raw_proof.get("axes") if isinstance(raw_proof.get("axes"), Mapping) else {}
    freshness = axes.get("freshness") if isinstance(axes.get("freshness"), Mapping) else {}
    accuracy = axes.get("accuracy") if isinstance(axes.get("accuracy"), Mapping) else {}
    cost = axes.get("cost") if isinstance(axes.get("cost"), Mapping) else {}
    speed = axes.get("speed") if isinstance(axes.get("speed"), Mapping) else {}
    zero_cap = (
        raw_proof.get("zero_cap_policy")
        if isinstance(raw_proof.get("zero_cap_policy"), Mapping)
        else {}
    )

    provenance = str(raw_proof.get("provenance") or "UNMEASURED").strip() or "UNMEASURED"

    raw_measured = raw_proof.get("measured_axes_count")
    if isinstance(raw_measured, int) and not isinstance(raw_measured, bool):
        measured_axes_count = max(0, raw_measured)
    else:
        measured_axes_count = sum(
            1
            for ax in (freshness, accuracy, cost, speed)
            if str(ax.get("status") or "").strip().upper() == "MEASURED"
        )

    raw_total = raw_proof.get("total_axes_count")
    if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total > 0:
        total_axes_count = raw_total
    else:
        total_axes_count = 4

    freshness_latest_utc = (
        raw_proof.get("freshness_latest_utc")
        or freshness.get("latest_timestamp_utc")
        or freshness.get("latest_utc")
        or None
    )
    if isinstance(freshness_latest_utc, str):
        freshness_latest_utc = freshness_latest_utc.strip() or None

    accuracy_effective_ratio = (
        raw_proof.get("accuracy_effective_ratio")
        if "accuracy_effective_ratio" in raw_proof
        else accuracy.get("effective_ratio")
    )
    accuracy_perturbation_pass_rate = (
        raw_proof.get("accuracy_perturbation_pass_rate")
        if "accuracy_perturbation_pass_rate" in raw_proof
        else accuracy.get("perturbation_pass_rate")
    )
    cost_total_measured_usd = (
        raw_proof.get("cost_total_measured_usd")
        if "cost_total_measured_usd" in raw_proof
        else cost.get("total_measured_usd", cost.get("total_usd"))
    )
    cost_zero_dollar_s0_share = (
        raw_proof.get("cost_zero_dollar_s0_share")
        if "cost_zero_dollar_s0_share" in raw_proof
        else cost.get("zero_dollar_s0_share", cost.get("s0_share"))
    )
    speed_s0_hit_rate = (
        raw_proof.get("speed_s0_hit_rate")
        if "speed_s0_hit_rate" in raw_proof
        else speed.get("s0_hit_rate", speed.get("hit_rate"))
    )

    if "uncapped" in raw_proof and isinstance(raw_proof.get("uncapped"), bool):
        uncapped = bool(raw_proof["uncapped"])
    elif "openrouter_floor_uncapped" in zero_cap:
        uncapped = bool(zero_cap.get("openrouter_floor_uncapped"))
    else:
        uncapped = zero_cap.get("daily_budget_usd") is None

    return {
        "provenance": provenance,
        "measured_axes_count": measured_axes_count,
        "total_axes_count": total_axes_count,
        "freshness_latest_utc": freshness_latest_utc,
        "accuracy_effective_ratio": accuracy_effective_ratio,
        "accuracy_perturbation_pass_rate": accuracy_perturbation_pass_rate,
        "cost_total_measured_usd": cost_total_measured_usd,
        "cost_zero_dollar_s0_share": cost_zero_dollar_s0_share,
        "speed_s0_hit_rate": speed_s0_hit_rate,
        "uncapped": uncapped,
    }


def format_vitals_banner(
    report: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> str:
    """Render a compact ``[META-RSI VITALS]`` banner, or ``''`` when there are no alarms."""
    alarms = report.get("alarms")
    summary = extract_compounding_proof_summary(report, ops_dir=ops_dir)
    lines: list[str] = []
    if isinstance(alarms, list) and alarms:
        lines.append("[META-RSI VITALS]")
        for item in alarms:
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("code", "ALARM"))
            severity = str(item.get("severity", "warning")).upper()
            detail = str(item.get("detail", "")).strip()
            lines.append(f"- [{severity}] {code}: {detail}")
            hint = str(item.get("remediation") or get_remediation_hint(code)).strip()
            if hint:
                lines.append(f"  -> Fix: {hint}")
    if summary is not None:
        lines.append(
            f"[COMPOUNDING PROOF] provenance={summary['provenance']} "
            f"measured={summary['measured_axes_count']}/{summary['total_axes_count']} "
            f"freshness={_fmt_proof_val(summary['freshness_latest_utc'])} "
            f"cost_usd={_fmt_proof_val(summary['cost_total_measured_usd'])} "
            f"s0_share={_fmt_proof_val(summary['cost_zero_dollar_s0_share'])}"
        )
    if ops_dir is not None:
        drilldown = collect_degraded_organs_drilldown(ops_dir=ops_dir, vitals_report=report)
        if drilldown:
            lines.append(format_degraded_organs_plain(drilldown))
    rendered = "\n".join(lines)
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        extra: dict[str, Any] = {"format": "banner", "rendered_len": len(rendered)}
        if summary is not None:
            extra["compounding_provenance"] = summary["provenance"]
        _emit_reporting_telemetry(
            event="vitals.reporting.rendered",
            consumer_id="fractalpus.hooks.session_start",
            activation_mechanism="fractalpus.vitals.reporting:format_vitals_banner",
            is_effective=bool(rendered),
            before="raw_report",
            after=f"banner_len={len(rendered)}",
            receipt_id=f"banner:{len(rendered)}",
            extra_detail=extra,
        )
    return rendered


def _escape_md_cell(value: Any) -> str:
    """Escape a value for safe single-line embedding in a Markdown table cell."""
    text = " ".join(str(value or "").splitlines()).strip()
    return text.replace("|", "\\|")


def _append_compounding_markdown(lines: list[str], summary: Mapping[str, Any]) -> None:
    acc_eff = _fmt_proof_val(summary.get("accuracy_effective_ratio"))
    acc_pert = _fmt_proof_val(summary.get("accuracy_perturbation_pass_rate"))
    cost_usd = _fmt_proof_val(summary.get("cost_total_measured_usd"))
    s0_share = _fmt_proof_val(summary.get("cost_zero_dollar_s0_share"))
    speed_hit = _fmt_proof_val(summary.get("speed_s0_hit_rate"))
    zero_cap = "uncapped" if summary.get("uncapped") else "capped"
    lines.extend(
        [
            "",
            "### 4-Axis Compounding Proof",
            "",
            "| Field | Value |",
            "| :--- | :--- |",
            f"| Provenance | `{_escape_md_cell(summary.get('provenance'))}` |",
            f"| Measured Axes | `{summary.get('measured_axes_count', 0)}/{summary.get('total_axes_count', 4)}` |",
            f"| Freshness | `{_escape_md_cell(_fmt_proof_val(summary.get('freshness_latest_utc')))}` |",
            f"| Accuracy | `effective_ratio={_escape_md_cell(acc_eff)}, perturbation_pass_rate={_escape_md_cell(acc_pert)}` |",
            f"| Cost | `total_usd={_escape_md_cell(cost_usd)}, zero_dollar_s0_share={_escape_md_cell(s0_share)}` |",
            f"| Speed | `s0_hit_rate={_escape_md_cell(speed_hit)}` |",
            f"| Zero-Cap | `{zero_cap}` |",
        ]
    )


def format_vitals_markdown(
    report: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> str:
    """Render a deterministic, single-screen Markdown vitals dashboard table."""
    status = str(report.get("status", "ok")).strip().upper() or "OK"
    health_state = str(report.get("health_state", "unknown")).strip() or "unknown"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []
    summary = extract_compounding_proof_summary(report, ops_dir=ops_dir)

    lines = [
        "## Meta-RSI Vitals",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| Status | `{_escape_md_cell(status)}` |",
        f"| Health State | `{_escape_md_cell(health_state)}` |",
        f"| Active Alarms | `{len(alarms)}` |",
    ]
    if report.get("elapsed_ms") is not None:
        lines.append(f"| Elapsed | `{_escape_md_cell(report.get('elapsed_ms'))} ms` |")

    lines.append("")
    if not alarms:
        lines.append("No active alarms.")
        if summary is not None:
            _append_compounding_markdown(lines, summary)
        return "\n".join(lines)

    lines.extend(
        [
            "| Severity | Code | Detail | Remediation |",
            "| :--- | :--- | :--- | :--- |",
        ]
    )
    for item in alarms:
        code = str(item.get("code", "ALARM")).strip() or "ALARM"
        severity = str(item.get("severity", "warning")).strip().upper() or "WARNING"
        detail = _escape_md_cell(item.get("detail", ""))
        hint = _escape_md_cell(item.get("remediation") or get_remediation_hint(code) or "-")
        lines.append(
            f"| `{_escape_md_cell(severity)}` | `{_escape_md_cell(code)}` | {detail} | {hint} |"
        )
    if summary is not None:
        _append_compounding_markdown(lines, summary)
    return "\n".join(lines)


def format_vitals_table(
    report: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> str:
    """Render a compact aligned ASCII table summary for terminal output."""
    status = str(report.get("status", "ok")).strip().upper() or "OK"
    health_state = str(report.get("health_state", "unknown")).strip() or "unknown"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []
    summary = extract_compounding_proof_summary(report, ops_dir=ops_dir)

    def _sanitize(value: Any) -> str:
        return " ".join(str(value or "").splitlines()).strip()

    def _compounding_line(proof: Mapping[str, Any]) -> str:
        return (
            f"Compounding Proof: provenance={_sanitize(proof.get('provenance'))} | "
            f"axes={proof.get('measured_axes_count', 0)}/{proof.get('total_axes_count', 4)} | "
            f"freshness={_fmt_proof_val(proof.get('freshness_latest_utc'))} | "
            f"cost_usd={_fmt_proof_val(proof.get('cost_total_measured_usd'))} | "
            f"s0_share={_fmt_proof_val(proof.get('cost_zero_dollar_s0_share'))} | "
            f"s0_hit={_fmt_proof_val(proof.get('speed_s0_hit_rate'))} | "
            f"uncapped={'yes' if proof.get('uncapped') else 'no'}"
        )

    parts = [
        "META-RSI VITALS",
        f"Status: {status}",
        f"Health: {health_state}",
        f"Alarms: {len(alarms)}",
    ]
    if report.get("elapsed_ms") is not None:
        parts.append(f"Elapsed: {_sanitize(report.get('elapsed_ms'))} ms")
    header = " | ".join(parts)

    if not alarms:
        if summary is not None:
            return f"{header}\nNo active alarms.\n{_compounding_line(summary)}"
        return f"{header}\nNo active alarms."

    headers = ("SEVERITY", "CODE", "DETAIL", "REMEDIATION")
    rows: list[tuple[str, str, str, str]] = []
    for item in alarms:
        code = _sanitize(item.get("code", "ALARM")) or "ALARM"
        severity = (_sanitize(item.get("severity", "warning")) or "warning").upper()
        detail = _sanitize(item.get("detail", ""))
        hint = _sanitize(item.get("remediation") or get_remediation_hint(code) or "-") or "-"
        rows.append((severity, code, detail, hint))

    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    table_header = "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()
    table_sep = "  ".join("-" * w for w in widths).rstrip()
    table_rows = [
        "  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip()
        for row in rows
    ]
    out_lines = [header, "", table_header, table_sep, *table_rows]
    if summary is not None:
        out_lines.append(_compounding_line(summary))
    return "\n".join(out_lines)


def format_vitals_oneline(
    report: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> str:
    """Render a compact single-line KPI summary for hooks, headers, and CI logs."""
    def _sanitize(value: Any) -> str:
        return " ".join(str(value or "").splitlines()).strip()

    status = _sanitize(report.get("status", "ok")).upper() or "OK"
    health_state = _sanitize(report.get("health_state", "unknown")) or "unknown"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []
    codes = sorted({
        _sanitize(a.get("code", ""))
        for a in alarms
        if _sanitize(a.get("code", ""))
    })
    summary = extract_compounding_proof_summary(report, ops_dir=ops_dir)

    parts = [
        f"vitals={status}",
        f"alarms={len(alarms)}",
        f"health={health_state}",
    ]
    if codes:
        parts.append(f"codes={','.join(codes)}")
    if report.get("elapsed_ms") is not None:
        parts.append(f"elapsed={_sanitize(report.get('elapsed_ms'))}ms")
    if summary is not None:
        parts.append(
            f"compounding={_sanitize(summary['provenance'])}:"
            f"{summary['measured_axes_count']}/{summary['total_axes_count']}"
        )
    return " ".join(parts)


def format_vitals_json_summary(
    report: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return a compact deterministic JSON KPI summary for shift handoffs."""
    status = str(report.get("status", "ok")).strip().lower() or "ok"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []
    alarm_codes = sorted({str(a.get("code", "")).strip() for a in alarms if str(a.get("code", "")).strip()})
    summary = extract_compounding_proof_summary(report, ops_dir=ops_dir)

    raw_hints = report.get("remediation_hints")
    hints_map = raw_hints if isinstance(raw_hints, Mapping) else {}
    remediation_codes: set[str] = set()
    for code, hint in hints_map.items():
        code_str = str(code or "").strip()
        if code_str and str(hint or "").strip():
            remediation_codes.add(code_str)
    for alarm in alarms:
        code_str = str(alarm.get("code", "")).strip()
        if not code_str:
            continue
        hint = str(alarm.get("remediation") or get_remediation_hint(code_str)).strip()
        if hint:
            remediation_codes.add(code_str)

    if not alarms:
        recommended_action = "continue"
    elif _has_failing_alarm(alarms, strict_advisory=False):
        recommended_action = "remediate"
    else:
        recommended_action = "review_advisories"

    if os.environ.get("FRACTALPUS_OPS_DIR"):
        extra_detail: dict[str, Any] = {
            "format": "json_summary",
            "status": status,
            "alarms_count": len(alarms),
            "recommended_action": recommended_action,
        }
        if summary is not None:
            extra_detail["compounding_provenance"] = summary["provenance"]
        _emit_reporting_telemetry(
            event="vitals.reporting.rendered",
            consumer_id="fractalpus.shift_handoff",
            activation_mechanism="fractalpus.vitals.reporting:format_vitals_json_summary",
            is_effective=True,
            before="raw_report",
            after=f"status={status}:alarms={len(alarms)}:action={recommended_action}",
            receipt_id=f"json_summary:{status}:{len(alarms)}:{recommended_action}",
            extra_detail=extra_detail,
        )

    result: dict[str, Any] = {
        "alarm_codes": alarm_codes,
        "alarm_count": len(alarms),
        "recommended_action": recommended_action,
        "remediation_count": len(remediation_codes),
        "status": status,
    }
    if summary is not None:
        result["compounding_proof"] = summary
    return result


def compute_baseline_diff(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute a structured diff between ``current`` and ``baseline`` vitals reports."""

    def _extract_alarms(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        raw = report.get("alarms")
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, Mapping)]

    def _extract_codes(alarms: list[Mapping[str, Any]]) -> set[str]:
        codes: set[str] = set()
        for item in alarms:
            code = str(item.get("code") or "").strip()
            if code:
                codes.add(code)
        return codes

    def _extract_health(report: Mapping[str, Any]) -> str:
        raw = str(report.get("health_state") or "").strip()
        return raw if raw else "unknown"

    baseline_alarms = _extract_alarms(baseline)
    current_alarms = _extract_alarms(current)
    baseline_codes = _extract_codes(baseline_alarms)
    current_codes = _extract_codes(current_alarms)

    baseline_health = _extract_health(baseline)
    current_health = _extract_health(current)
    health_changed = current_health != baseline_health
    health_transition = (
        f"{baseline_health} -> {current_health}" if health_changed else "unchanged"
    )

    cur_elapsed = current.get("elapsed_ms")
    base_elapsed = baseline.get("elapsed_ms")
    elapsed_ms_delta: float | int | None
    if (
        isinstance(cur_elapsed, (int, float))
        and not isinstance(cur_elapsed, bool)
        and isinstance(base_elapsed, (int, float))
        and not isinstance(base_elapsed, bool)
    ):
        raw_delta = cur_elapsed - base_elapsed
        elapsed_ms_delta = round(raw_delta, 3) if isinstance(raw_delta, float) else int(raw_delta)
    else:
        elapsed_ms_delta = None

    return {
        "alarm_count_delta": len(current_alarms) - len(baseline_alarms),
        "baseline_alarm_count": len(baseline_alarms),
        "current_alarm_count": len(current_alarms),
        "baseline_health_state": baseline_health,
        "current_health_state": current_health,
        "health_state_transition": health_transition,
        "health_changed": health_changed,
        "elapsed_ms_delta": elapsed_ms_delta,
        "added_alarm_codes": sorted(current_codes - baseline_codes),
        "resolved_alarm_codes": sorted(baseline_codes - current_codes),
    }


def format_baseline_diff(diff: Mapping[str, Any]) -> str:
    """Format a ``compute_baseline_diff`` mapping as a compact single-line summary."""
    delta = int(diff.get("alarm_count_delta", 0))
    base_count = int(diff.get("baseline_alarm_count", 0))
    cur_count = int(diff.get("current_alarm_count", 0))
    if diff.get("health_changed"):
        base_health = str(diff.get("baseline_health_state") or "unknown").strip() or "unknown"
        cur_health = str(diff.get("current_health_state") or "unknown").strip() or "unknown"
        health_part = f"health={base_health}->{cur_health}"
    else:
        health_part = "health=unchanged"

    raw_added = diff.get("added_alarm_codes")
    added = [str(c).strip() for c in raw_added if str(c).strip()] if isinstance(raw_added, list) else []
    raw_resolved = diff.get("resolved_alarm_codes")
    resolved = [str(c).strip() for c in raw_resolved if str(c).strip()] if isinstance(raw_resolved, list) else []

    parts = [
        "baseline-diff:",
        f"alarms={delta:+d} ({base_count}->{cur_count})",
        health_part,
        f"added={','.join(added) if added else '-'}",
        f"resolved={','.join(resolved) if resolved else '-'}",
    ]
    elapsed_delta = diff.get("elapsed_ms_delta")
    if isinstance(elapsed_delta, (int, float)) and not isinstance(elapsed_delta, bool):
        parts.append(f"elapsed={elapsed_delta:+g}ms")
    return " ".join(parts)


def _parse_board_audit_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize a ``gh_board.py audit --json`` payload into the cache schema."""
    summary = data.get("summary") if isinstance(data.get("summary"), Mapping) else {}
    by_kind = summary.get("by_kind") if isinstance(summary.get("by_kind"), Mapping) else {}
    findings = data.get("findings") if isinstance(data.get("findings"), list) else []

    def _is_mega_epic_finding(item: Mapping[str, Any]) -> bool:
        raw_labels = item.get("labels")
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                name = str(lbl.get("name") if isinstance(lbl, Mapping) else lbl).strip().lower()
                if name in {"type:mega-epic", "type:epic"}:
                    return True
        title = str(item.get("title") or "").strip().upper()
        return title.startswith("[MEGA")

    def _count_kind(kind: str, *, skip_protected: bool = False) -> int:
        raw_count = by_kind.get(kind)
        if isinstance(raw_count, int) and not isinstance(raw_count, bool):
            return max(0, raw_count)
        count = 0
        for item in findings:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("kind") or "").strip() != kind:
                continue
            if skip_protected and bool(item.get("protected")):
                continue
            count += 1
        return count

    stale_in_progress = _count_kind("stale_in_progress", skip_protected=True)
    starved_mega_epics = _count_kind("mega_epic_starvation")
    mega_epic_close_readiness = _count_kind("mega_epic_close_readiness")
    mega_epic_unlinked_epic = _count_kind("mega_epic_unlinked_epic")

    # Persistent type:mega-epic containers with 0 open sub-issues are starved for
    # next-generation sub-issues, not close candidates when old child PRs referenced them.
    suppressed_mega_epic_closes = 0
    reclassified_starved = 0
    if findings:
        for item in findings:
            if not isinstance(item, Mapping):
                continue
            if not _is_mega_epic_finding(item):
                continue
            kind = str(item.get("kind") or "").strip()
            if kind == "merged_pr_unclosed_issue":
                suppressed_mega_epic_closes += 1
            elif kind == "mega_epic_close_readiness":
                reclassified_starved += 1
        if reclassified_starved:
            mega_epic_close_readiness = max(0, mega_epic_close_readiness - reclassified_starved)
            starved_mega_epics += reclassified_starved

    raw_total = summary.get("total_findings")
    if isinstance(raw_total, int) and not isinstance(raw_total, bool):
        total_findings = max(0, raw_total)
    elif findings:
        total_findings = len(findings)
    else:
        total_findings = (
            stale_in_progress
            + starved_mega_epics
            + mega_epic_close_readiness
            + mega_epic_unlinked_epic
        )

    raw_active = data.get("active_board_issues")
    if not (isinstance(raw_active, int) and not isinstance(raw_active, bool)):
        for key in ("active_board_issues", "open_issues", "total_open_issues", "in_progress"):
            cand = summary.get(key)
            if isinstance(cand, int) and not isinstance(cand, bool):
                raw_active = cand
                break
    if isinstance(raw_active, int) and not isinstance(raw_active, bool):
        active_board_issues = max(0, raw_active)
    elif findings:
        distinct_issues = {
            item.get("number") or item.get("issue") or item.get("issue_number")
            for item in findings
            if isinstance(item, Mapping)
            and (item.get("number") or item.get("issue") or item.get("issue_number")) is not None
        }
        active_board_issues = len(distinct_issues) if distinct_issues else total_findings
    else:
        active_board_issues = total_findings

    raw_merged = data.get("recent_merged_prs")
    if not (isinstance(raw_merged, int) and not isinstance(raw_merged, bool)):
        for key in ("recent_merged_prs", "merged_prs"):
            cand = summary.get(key)
            if isinstance(cand, int) and not isinstance(cand, bool):
                raw_merged = cand
                break
    if isinstance(raw_merged, int) and not isinstance(raw_merged, bool):
        recent_merged_prs = max(0, raw_merged)
    else:
        recent_merged_prs = _count_kind("merged_pr_unclosed_issue")

    now = time.time()
    generated_at_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
    last_board_update_utc = (
        str(data.get("last_board_update_utc")).strip()
        if isinstance(data.get("last_board_update_utc"), str)
        and str(data.get("last_board_update_utc")).strip()
        else generated_at_iso.replace("+00:00", "Z")
    )
    return {
        "schema": BOARD_AUDIT_CACHE_SCHEMA,
        "generated_at": generated_at_iso,
        "generated_at_epoch": now,
        "last_board_update_utc": last_board_update_utc,
        "active_board_issues": active_board_issues,
        "recent_merged_prs": recent_merged_prs,
        "stale_in_progress": stale_in_progress,
        "starved_mega_epics": starved_mega_epics,
        "mega_epic_close_readiness": mega_epic_close_readiness,
        "mega_epic_unlinked_epic": mega_epic_unlinked_epic,
        "suppressed_mega_epic_closes": suppressed_mega_epic_closes,
        "total_findings": total_findings,
        "source": "org_vitals",
    }


def check_board_drift(
    repo_root: Path | str,
    *,
    run_audit: bool = False,
    cache_path: Path | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Read or refresh ``.ops/board_audit_cache.json`` and emit drift alarms."""
    root = Path(repo_root)
    target_cache = cache_path if cache_path is not None else (root / BOARD_AUDIT_CACHE_RELPATH)
    cache_data: dict[str, Any] | None = None
    refreshed = False

    if run_audit:
        gh_board_script = SCRIPTS_DIR / "gh_board.py"
        try:
            proc = subprocess.run(
                [sys.executable, str(gh_board_script), "audit", "--json"],
                cwd=str(root),
                timeout=timeout,
                check=False,
                capture_output=True,
                text=True,
                **windows_silent_subprocess_kwargs(),
            )
            stdout = (proc.stdout or "").strip()
            if stdout:
                raw = json.loads(stdout)
                if isinstance(raw, dict) and (proc.returncode == 0 or "findings" in raw or "summary" in raw):
                    cache_data = _parse_board_audit_payload(raw)
                    target_cache.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = target_cache.with_name(f".{target_cache.name}.{os.getpid()}.tmp")
                    tmp_path.write_text(
                        json.dumps(cache_data, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    os.replace(tmp_path, target_cache)
                    refreshed = True
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
            cache_data = None

    if cache_data is None:
        cache_data = _read_json_object(target_cache)

    alarms: list[dict[str, Any]] = []
    if isinstance(cache_data, Mapping):
        stale = int(cache_data.get("stale_in_progress") or 0)
        starved = int(cache_data.get("starved_mega_epics") or 0)
        if stale > 0:
            alarms.append(
                {
                    "code": "BOARD_STALE_IN_PROGRESS",
                    "severity": _ADVISORY_SEVERITY,
                    "message": f"{stale} non-protected stale in_progress issue(s) detected on board.",
                    "remediation": get_remediation_hint("BOARD_STALE_IN_PROGRESS"),
                }
            )
        if starved > 0:
            alarms.append(
                {
                    "code": "BOARD_MEGA_EPIC_STARVED",
                    "severity": _ADVISORY_SEVERITY,
                    "message": f"{starved} starved mega-epic(s) detected on board.",
                    "remediation": get_remediation_hint("BOARD_MEGA_EPIC_STARVED"),
                }
            )

    _emit_reporting_telemetry(
        event="vitals.reporting.board_drift_checked",
        consumer_id="fractalpus.vitals.cli",
        activation_mechanism="fractalpus.vitals.reporting:check_board_drift",
        is_effective=bool(
            refreshed
            or (isinstance(cache_data, Mapping) and len(cache_data) > 0)
            or alarms
        ),
        before="unchecked",
        after=f"refreshed={refreshed}:alarms={len(alarms)}",
        receipt_id=(
            f"board_drift:"
            f"{'refreshed' if refreshed else 'cached' if cache_data is not None else 'missing'}:"
            f"{len(alarms)}"
        ),
        ops_dir=root / ".ops",
        extra_detail={
            "refreshed": refreshed,
            "has_cache": cache_data is not None,
            "alarms_count": len(alarms),
        },
    )

    return {
        "schema": BOARD_AUDIT_CACHE_SCHEMA,
        "cache_path": str(target_cache),
        "refreshed": refreshed,
        "cache": cache_data,
        "alarms": alarms,
    }


def _append_step_summary(target: Path, markdown: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")
