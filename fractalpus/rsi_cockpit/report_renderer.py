from __future__ import annotations

import argparse
import dataclasses
import html
import json
from pathlib import Path
from typing import Any

CANONICAL_METRICS: tuple[str, ...] = (
    "release_cadence_minutes",
    "pr_ci_p50_seconds",
    "pr_ci_p95_seconds",
    "net_loc_delta",
    "shifts_root_file_count",
    "autopilot_status",
    "autopilot_duration_ms",
    "do_escape_count",
    "do_escape_rate",
    "do_coverage_ratio",
    "open_issue_count",
)

METRIC_LABELS: dict[str, str] = {
    "release_cadence_minutes": "Release Cadence",
    "pr_ci_p50_seconds": "PR CI Latency (p50)",
    "pr_ci_p95_seconds": "PR CI Latency (p95)",
    "net_loc_delta": "Net LOC Delta",
    "shifts_root_file_count": "Shifts Root Files",
    "autopilot_status": "Autopilot Status",
    "autopilot_duration_ms": "Autopilot Duration",
    "do_escape_count": "DO Escape Count",
    "do_escape_rate": "DO Escape Rate",
    "do_coverage_ratio": "DO Coverage Ratio",
    "open_issue_count": "Open Issues",
}

METRIC_HINTS: dict[str, str] = {
    "release_cadence_minutes": "Keep tag gaps at or under 10 minutes to stay in fast compounding flow.",
    "pr_ci_p50_seconds": "Check for slow tests or redundant setup steps keeping median CI above budget.",
    "pr_ci_p95_seconds": "Investigate flaky or tail-latency jobs pushing PR CI past the 60s target.",
    "net_loc_delta": "Audit new code for opportunities to delete obsolete branches or simplify helpers.",
    "shifts_root_file_count": "Clean up stray artifacts in the shifts root directory.",
    "autopilot_status": "Inspect the latest autopilot run log for failures or stalled steps.",
    "autopilot_duration_ms": "Profile autopilot steps to trim runtime regressions.",
    "do_escape_count": "Review recent escaped defects and tighten pre-merge verification gates.",
    "do_escape_rate": "Add targeted regression tests to drive escape rate back down.",
    "do_coverage_ratio": "Expand deterministic check coverage over critical paths.",
    "open_issue_count": "Triage and close stale or duplicate issues to reduce queue pressure.",
}

VERDICT_STYLES: dict[str, tuple[str, str, str]] = {
    "compounding": ("#10b981", "rgba(16, 185, 129, 0.16)", "Compounding"),
    "flat": ("#94a3b8", "rgba(148, 163, 184, 0.16)", "Flat"),
    "regressing": ("#ef4444", "rgba(239, 68, 68, 0.16)", "Regressing"),
    "insufficient_data": ("#f59e0b", "rgba(245, 158, 11, 0.16)", "Insufficient Data"),
}


def _esc(value: Any) -> str:
    """Escape any dynamic value for safe HTML attribute/text interpolation."""
    return html.escape(str(value), quote=True)


def _as_dict(obj: Any) -> dict[str, Any]:
    """Convert a dataclass, object with .to_dict(), or dict to a plain dict."""
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, dict):
            return result
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if hasattr(obj, "__dict__"):
        return dict(vars(obj))
    return {}


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _format_number(value: Any, unit: str = "") -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        text = f"{value:,}"
    elif isinstance(value, float):
        if value.is_integer():
            text = f"{int(value):,}"
        else:
            text = f"{value:.2f}"
    else:
        text = str(value)
    if unit:
        if unit == "%":
            return f"{text}%"
        return f"{text} {unit}"
    return text


def _metric_label(name: str) -> str:
    return METRIC_LABELS.get(name, name.replace("_", " ").title())


def _normalize_metrics(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw_metrics = snapshot.get("metrics") or {}
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_metrics, dict):
        for key, val in raw_metrics.items():
            out[str(key)] = _as_dict(val)
    return out


def _normalize_deltas(receipt: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw_deltas = receipt.get("metric_deltas") or {}
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_deltas, dict):
        for key, val in raw_deltas.items():
            out[str(key)] = _as_dict(val)
    return out


def _normalize_alarms(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    raw = receipt.get("alarms") or []
    if not isinstance(raw, list):
        return []
    return [_as_dict(item) for item in raw]


def _normalize_history(receipt: dict[str, Any], history: list[Any] | None) -> list[dict[str, Any]]:
    source = history if history is not None else (receipt.get("wave_history") or [])
    if not isinstance(source, list):
        return []
    return [_as_dict(item) for item in source]


def _extract_metric_from_entry(entry: dict[str, Any], metric_name: str) -> float | None:
    """Extract a numeric metric value from a history entry (snapshot, receipt, or flat dict)."""
    if metric_name in entry:
        raw = entry[metric_name]
        if isinstance(raw, dict):
            val = _to_float(raw.get("value"))
            if val is not None:
                return val
        else:
            val = _to_float(raw)
            if val is not None:
                return val
    metrics = entry.get("metrics")
    if isinstance(metrics, dict) and metric_name in metrics:
        m = _as_dict(metrics[metric_name])
        if m.get("status") != "unavailable":
            val = _to_float(m.get("value"))
            if val is not None:
                return val
    snapshot = _as_dict(entry.get("snapshot"))
    if snapshot:
        snap_metrics = snapshot.get("metrics")
        if isinstance(snap_metrics, dict) and metric_name in snap_metrics:
            m = _as_dict(snap_metrics[metric_name])
            if m.get("status") != "unavailable":
                val = _to_float(m.get("value"))
                if val is not None:
                    return val
    return None


def _extract_label_from_entry(entry: dict[str, Any], index: int) -> str:
    for key in ("wave_label", "label", "tag", "name", "to_tag"):
        val = entry.get(key)
        if val:
            return str(val)
    snapshot = _as_dict(entry.get("snapshot"))
    if snapshot.get("wave_label"):
        return str(snapshot["wave_label"])
    return f"W{index + 1}"


def _build_series(
    history_items: list[dict[str, Any]],
    snapshot_metrics: dict[str, dict[str, Any]],
    wave_label: str,
    metric_name: str,
) -> list[tuple[str, float]]:
    points: list[tuple[str, float]] = []
    for idx, item in enumerate(history_items):
        val = _extract_metric_from_entry(item, metric_name)
        if val is not None:
            points.append((_extract_label_from_entry(item, idx), val))
    if not points:
        current = snapshot_metrics.get(metric_name, {})
        if current and current.get("status") != "unavailable":
            val = _to_float(current.get("value"))
            if val is not None:
                points.append((wave_label, val))
    return points


def _render_unavailable_svg(title: str, subtitle: str) -> str:
    return (
        '<svg class="chart-svg" viewBox="0 0 420 190" role="img" '
        f'aria-label="{_esc(title)} unavailable">'
        '<rect x="1" y="1" width="418" height="188" rx="10" fill="#0f172a" stroke="#1e293b" />'
        f'<text x="210" y="88" text-anchor="middle" fill="#f59e0b" font-size="14" font-weight="700">UNAVAILABLE</text>'
        f'<text x="210" y="112" text-anchor="middle" fill="#94a3b8" font-size="11">{_esc(subtitle)}</text>'
        "</svg>"
    )


def _render_line_chart_svg(
    title: str,
    points: list[tuple[str, float]],
    *,
    threshold: float,
    threshold_label: str,
    unit: str,
    line_color: str,
) -> str:
    if not points:
        return _render_unavailable_svg(title, f"No {title.lower()} data captured yet")

    width, height = 420, 190
    pad_l, pad_r, pad_t, pad_b = 46, 20, 26, 36
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    values = [p[1] for p in points]
    max_val = max(max(values), threshold) * 1.15
    if max_val <= 0:
        max_val = threshold * 1.2 if threshold > 0 else 10.0
    min_val = 0.0

    def x_pos(i: int) -> float:
        if len(points) == 1:
            return pad_l + plot_w / 2.0
        return pad_l + (plot_w * i) / (len(points) - 1)

    def y_pos(v: float) -> float:
        ratio = (v - min_val) / (max_val - min_val)
        return pad_t + plot_h * (1.0 - ratio)

    thresh_y = y_pos(threshold)
    coords = [(x_pos(i), y_pos(v), lbl, v) for i, (lbl, v) in enumerate(points)]
    poly_points = " ".join(f"{cx:.1f},{cy:.1f}" for cx, cy, _, _ in coords)

    parts = [
        f'<svg class="chart-svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}">',
        f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="10" fill="#0f172a" stroke="#1e293b" />',
        f'<line x1="{pad_l}" y1="{thresh_y:.1f}" x2="{width - pad_r}" y2="{thresh_y:.1f}" '
        'stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="5,4" />',
        f'<text x="{width - pad_r}" y="{max(pad_t + 10, thresh_y - 5):.1f}" '
        f'text-anchor="end" fill="#f59e0b" font-size="10">{_esc(threshold_label)}</text>',
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#334155" stroke-width="1" />',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{width - pad_r}" y2="{pad_t + plot_h}" stroke="#334155" stroke-width="1" />',
        f'<text x="{pad_l - 6}" y="{pad_t + 4}" text-anchor="end" fill="#64748b" font-size="9">{_esc(f"{max_val:.0f}")}</text>',
        f'<text x="{pad_l - 6}" y="{pad_t + plot_h + 3}" text-anchor="end" fill="#64748b" font-size="9">0</text>',
    ]
    if len(coords) > 1:
        parts.append(
            f'<polyline fill="none" stroke="{line_color}" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round" points="{poly_points}" />'
        )
    for cx, cy, lbl, v in coords:
        dot_color = "#ef4444" if v > threshold else line_color
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4" fill="{dot_color}" stroke="#0f172a" stroke-width="1.5">'
            f"<title>{_esc(lbl)}: {_esc(_format_number(v, unit))}</title></circle>"
        )
        short_lbl = lbl if len(lbl) <= 10 else lbl[-10:]
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 14}" text-anchor="middle" fill="#94a3b8" font-size="9">{_esc(short_lbl)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _render_diverging_bar_svg(title: str, points: list[tuple[str, float]]) -> str:
    if not points:
        return _render_unavailable_svg(title, "No net LOC delta data captured yet")

    width, height = 420, 190
    pad_l, pad_r, pad_t, pad_b = 46, 20, 26, 36
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    max_abs = max((abs(v) for _, v in points), default=10.0) * 1.15
    if max_abs <= 0:
        max_abs = 10.0

    zero_y = pad_t + plot_h / 2.0
    slot_w = plot_w / max(len(points), 1)
    bar_w = min(36.0, max(10.0, slot_w * 0.58))

    parts = [
        f'<svg class="chart-svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}">',
        f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="10" fill="#0f172a" stroke="#1e293b" />',
        f'<line x1="{pad_l}" y1="{zero_y:.1f}" x2="{width - pad_r}" y2="{zero_y:.1f}" stroke="#64748b" stroke-width="1.2" />',
        f'<text x="{pad_l - 6}" y="{pad_t + 6}" text-anchor="end" fill="#64748b" font-size="9">+{_esc(f"{max_abs:.0f}")}</text>',
        f'<text x="{pad_l - 6}" y="{zero_y + 3:.1f}" text-anchor="end" fill="#94a3b8" font-size="9">0</text>',
        f'<text x="{pad_l - 6}" y="{pad_t + plot_h}" text-anchor="end" fill="#64748b" font-size="9">-{_esc(f"{max_abs:.0f}")}</text>',
    ]
    for i, (lbl, v) in enumerate(points):
        cx = pad_l + slot_w * i + slot_w / 2.0
        bx = cx - bar_w / 2.0
        bh = (abs(v) / max_abs) * (plot_h / 2.0)
        if v <= 0:
            by = zero_y
            color = "#10b981"
        else:
            by = zero_y - bh
            color = "#38bdf8" if v < 500 else "#f59e0b"
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(bh, 2.0):.1f}" rx="3" fill="{color}">'
            f"<title>{_esc(lbl)}: {_esc(f'{v:+.0f} LOC')}</title></rect>"
        )
        short_lbl = lbl if len(lbl) <= 10 else lbl[-10:]
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 14}" text-anchor="middle" fill="#94a3b8" font-size="9">{_esc(short_lbl)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _render_latency_bar_svg(
    title: str,
    points: list[tuple[str, float]],
    *,
    threshold: float = 60.0,
) -> str:
    if not points:
        return _render_unavailable_svg(title, "No PR CI latency data captured yet")

    width, height = 420, 190
    pad_l, pad_r, pad_t, pad_b = 46, 20, 26, 36
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    max_val = max(max((v for _, v in points), default=threshold), threshold) * 1.15
    if max_val <= 0:
        max_val = 60.0

    thresh_y = pad_t + plot_h * (1.0 - threshold / max_val)
    slot_w = plot_w / max(len(points), 1)
    bar_w = min(36.0, max(10.0, slot_w * 0.58))

    parts = [
        f'<svg class="chart-svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}">',
        f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="10" fill="#0f172a" stroke="#1e293b" />',
        f'<line x1="{pad_l}" y1="{thresh_y:.1f}" x2="{width - pad_r}" y2="{thresh_y:.1f}" '
        'stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="5,4" />',
        f'<text x="{width - pad_r}" y="{max(pad_t + 10, thresh_y - 5):.1f}" '
        'text-anchor="end" fill="#f59e0b" font-size="10">60s budget</text>',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{width - pad_r}" y2="{pad_t + plot_h}" stroke="#334155" stroke-width="1" />',
        f'<text x="{pad_l - 6}" y="{pad_t + 6}" text-anchor="end" fill="#64748b" font-size="9">{_esc(f"{max_val:.0f}s")}</text>',
        f'<text x="{pad_l - 6}" y="{pad_t + plot_h + 3}" text-anchor="end" fill="#64748b" font-size="9">0s</text>',
    ]
    for i, (lbl, v) in enumerate(points):
        cx = pad_l + slot_w * i + slot_w / 2.0
        bx = cx - bar_w / 2.0
        bh = (max(v, 0.0) / max_val) * plot_h
        by = pad_t + plot_h - bh
        color = "#ef4444" if v > threshold else "#38bdf8"
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(bh, 2.0):.1f}" rx="3" fill="{color}">'
            f"<title>{_esc(lbl)}: {_esc(f'{v:.1f}s')}</title></rect>"
        )
        short_lbl = lbl if len(lbl) <= 10 else lbl[-10:]
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 14}" text-anchor="middle" fill="#94a3b8" font-size="9">{_esc(short_lbl)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _summarize_plain_english(
    deltas: dict[str, dict[str, Any]],
    alarms: list[dict[str, Any]],
    unavailable: list[str],
) -> tuple[str, str, str]:
    improved: list[str] = []
    regressed: list[str] = []
    simplified: list[str] = []

    for key, info in deltas.items():
        direction = str(info.get("direction", "")).lower()
        label = _metric_label(key)
        if key == "net_loc_delta":
            curr = _to_float(info.get("current"))
            if curr is not None and curr < 0:
                simplified.append(f"{label} ({curr:+.0f})")
        if direction == "improved":
            improved.append(label)
        elif direction == "regressed":
            regressed.append(label)

    sped_up_text = (
        f"Improved metrics: {', '.join(improved)}."
        if improved
        else "No confirmed speedups yet (insufficient prior baseline or flat readings)."
    )
    simplified_text = (
        f"Simplifications: {', '.join(simplified)}."
        if simplified
        else "No net LOC reduction recorded in this wave."
    )
    if alarms:
        alarm_text = f"{len(alarms)} regression alarm(s) tripped right now. Review the alarms panel below."
    else:
        alarm_text = "0 regression alarms tripped right now."
    if regressed:
        alarm_text += f" Watch list: {', '.join(regressed)}."
    if unavailable:
        alarm_text += f" {len(unavailable)} metric(s) reported UNAVAILABLE."
    return sped_up_text, simplified_text, alarm_text


def render_cockpit_html(receipt: Any, history: list[Any] | None = None) -> str:
    """Render a self-contained, zero-CDN, XSS-safe dark-mode HTML RSI cockpit."""
    data = _as_dict(receipt)
    snapshot = _as_dict(data.get("snapshot"))
    metrics = _normalize_metrics(snapshot)
    deltas = _normalize_deltas(data)
    alarms = _normalize_alarms(data)
    history_items = _normalize_history(data, history)

    wave_label = str(data.get("wave_label") or snapshot.get("wave_label") or "unknown-wave")
    prev_wave = str(
        data.get("previous_wave_label") or snapshot.get("previous_wave_label") or "none"
    )
    repo_name = str(snapshot.get("repo_name") or data.get("repo_name") or "unknown-repo")
    generated_utc = str(data.get("generated_utc") or snapshot.get("captured_utc") or "UNAVAILABLE")
    receipt_id = str(data.get("receipt_id") or "unsigned-draft")

    raw_verdict = str(data.get("compounding_verdict") or "insufficient_data").lower()
    v_color, v_bg, v_label = VERDICT_STYLES.get(raw_verdict, VERDICT_STYLES["insufficient_data"])
    score_val = _to_float(data.get("compounding_score"))
    score_text = f"{score_val:.1f}" if score_val is not None else "N/A"

    sig_alg = str(data.get("signature_alg") or "none")
    sig_hex = str(data.get("signature_hex") or "")
    sig_key_id = str(data.get("signing_key_id") or "none")
    sig_verified = data.get("verified")
    if sig_hex:
        if sig_verified is True:
            sig_status = "SIGNED & VERIFIED"
            sig_color = "#10b981"
        elif sig_verified is False:
            sig_status = "SIGNATURE MISMATCH"
            sig_color = "#ef4444"
        else:
            sig_status = "SIGNED"
            sig_color = "#38bdf8"
    else:
        sig_status = "UNSIGNED"
        sig_color = "#f59e0b"

    unavailable_list: list[str] = [str(x) for x in (data.get("unavailable_metrics") or [])]
    sped_up_text, simplified_text, alarm_text = _summarize_plain_english(
        deltas, alarms, unavailable_list
    )

    if alarms:
        alarm_cards = []
        for alarm in alarms:
            sev = str(alarm.get("severity") or "warning").upper()
            metric_name = str(alarm.get("metric") or "unknown")
            observed = alarm.get("observed", "UNAVAILABLE")
            threshold = alarm.get("threshold", "n/a")
            msg = str(alarm.get("message") or "Regression detected.")
            hint = METRIC_HINTS.get(metric_name, "Inspect the underlying telemetry source and recent commits.")
            sev_class = "alarm-critical" if sev in ("CRITICAL", "HIGH", "ERROR") else "alarm-warn"
            alarm_cards.append(
                f'<div class="alarm-card {sev_class}">'
                '<div class="alarm-head">'
                f'<span class="badge badge-sev">{_esc(sev)}</span>'
                f'<span class="alarm-metric">{_esc(_metric_label(metric_name))} <span class="mono-dim">({_esc(metric_name)})</span></span>'
                f'<span class="alarm-vals">observed <strong>{_esc(observed)}</strong> vs threshold <strong>{_esc(threshold)}</strong></span>'
                "</div>"
                f'<p class="alarm-msg">{_esc(msg)}</p>'
                f'<p class="alarm-hint">Action hint: {_esc(hint)}</p>'
                "</div>"
            )
        alarms_html = "".join(alarm_cards)
    else:
        alarms_html = (
            '<div class="alarm-clear">'
            '<span class="badge badge-ok">ALL CLEAR</span>'
            '<span>All clear — 0 regression alarms</span>'
            "</div>"
        )

    kpi_cards: list[str] = []
    for key in CANONICAL_METRICS:
        m = metrics.get(key, {})
        val = m.get("value")
        status = str(m.get("status") or ("unavailable" if val is None else "ok")).lower()
        unit = str(m.get("unit") or "")
        reason = m.get("reason")
        source = str(m.get("source") or "unavailable")
        is_unavailable = (not m) or status == "unavailable" or val is None

        if is_unavailable:
            reason_text = str(reason or "No reading available")
            kpi_cards.append(
                '<div class="kpi-card kpi-unavailable">'
                f'<div class="kpi-title">{_esc(_metric_label(key))}</div>'
                '<div class="kpi-value val-na">UNAVAILABLE</div>'
                f'<div class="kpi-meta"><span class="badge badge-na">{_esc(reason_text)}</span></div>'
                f'<div class="kpi-source">{_esc(source)}</div>'
                "</div>"
            )
        else:
            delta_info = deltas.get(key, {})
            direction = str(delta_info.get("direction") or "").lower()
            delta_val = delta_info.get("delta")
            delta_badge = ""
            if delta_val is not None:
                d_cls = (
                    "badge-ok"
                    if direction == "improved"
                    else ("badge-err" if direction == "regressed" else "badge-flat")
                )
                delta_badge = f'<span class="badge {d_cls}">{_esc(delta_val)} ({_esc(direction or "flat")})</span>'
            status_badge = f'<span class="badge badge-flat">{_esc(status)}</span>'
            kpi_cards.append(
                '<div class="kpi-card">'
                f'<div class="kpi-title">{_esc(_metric_label(key))}</div>'
                f'<div class="kpi-value">{_esc(_format_number(val, unit))}</div>'
                f'<div class="kpi-meta">{delta_badge or status_badge}</div>'
                f'<div class="kpi-source">{_esc(source)}</div>'
                "</div>"
            )

    cadence_pts = _build_series(history_items, metrics, wave_label, "release_cadence_minutes")
    loc_pts = _build_series(history_items, metrics, wave_label, "net_loc_delta")
    ci_pts = _build_series(history_items, metrics, wave_label, "pr_ci_p95_seconds")
    if not ci_pts:
        ci_pts = _build_series(history_items, metrics, wave_label, "pr_ci_p50_seconds")

    cadence_svg = _render_line_chart_svg(
        "Release Cadence",
        cadence_pts,
        threshold=10.0,
        threshold_label="10m target",
        unit="min",
        line_color="#10b981",
    )
    loc_svg = _render_diverging_bar_svg("Net LOC Delta", loc_pts)
    ci_svg = _render_latency_bar_svg("PR CI Latency", ci_pts, threshold=60.0)

    all_keys: list[str] = list(CANONICAL_METRICS)
    for k in metrics:
        if k not in all_keys:
            all_keys.append(k)

    table_rows: list[str] = []
    for key in all_keys:
        m = metrics.get(key, {})
        d = deltas.get(key, {})
        val = m.get("value")
        status = str(m.get("status") or ("unavailable" if val is None else "ok")).lower()
        unit = str(m.get("unit") or "")
        source = str(m.get("source") or "unavailable")
        is_unavailable = (not m) or status == "unavailable" or val is None
        curr_text = "UNAVAILABLE" if is_unavailable else _format_number(val, unit)
        prev_val = d.get("previous")
        prev_text = "—" if prev_val is None else _format_number(prev_val, unit)
        delta_val = d.get("delta")
        delta_text = "—" if delta_val is None else str(delta_val)
        direction = str(d.get("direction") or "—")
        table_rows.append(
            "<tr>"
            f"<td>{_esc(_metric_label(key))} <span class=\"mono-dim\">({_esc(key)})</span></td>"
            f"<td class=\"{'val-na' if is_unavailable else ''}\">{_esc(curr_text)}</td>"
            f"<td>{_esc(prev_text)}</td>"
            f"<td>{_esc(delta_text)}</td>"
            f"<td>{_esc(direction)}</td>"
            f"<td class=\"mono-dim\">{_esc(source)}</td>"
            f"<td>{_esc(status)}</td>"
            "</tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Fractalpus RSI Cockpit — {_esc(wave_label)}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #020617;
    --surface: #0f172a;
    --surface-2: #111c32;
    --border: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --dim: #64748b;
    --ok: #10b981;
    --warn: #f59e0b;
    --err: #ef4444;
    --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 24px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    line-height: 1.5;
  }}
  .container {{ max-width: 1220px; margin: 0 auto; }}
  .header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 16px;
    padding: 20px 24px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    margin-bottom: 18px;
  }}
  .header h1 {{ margin: 0 0 6px 0; font-size: 22px; letter-spacing: -0.02em; }}
  .header-meta {{ color: var(--muted); font-size: 13px; }}
  .header-meta strong {{ color: var(--text); }}
  .header-badges {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }}
  .gauge {{
    padding: 10px 16px;
    border-radius: 12px;
    border: 1px solid {v_color};
    background: {v_bg};
    text-align: center;
    min-width: 150px;
  }}
  .gauge-score {{ font-size: 24px; font-weight: 800; color: {v_color}; line-height: 1.1; }}
  .gauge-label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text); }}
  .sig-box {{
    padding: 10px 14px;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    font-size: 12px;
  }}
  .sig-status {{ font-weight: 700; color: {sig_color}; }}
  .panel {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
    margin-bottom: 18px;
  }}
  .panel h2 {{ margin: 0 0 12px 0; font-size: 15px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }}
  .summary-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }}
  .summary-item {{ background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; font-size: 14px; }}
  .summary-item strong {{ display: block; margin-bottom: 4px; color: var(--accent); font-size: 12px; text-transform: uppercase; }}
  .alarm-clear {{
    display: flex; align-items: center; gap: 10px;
    padding: 12px 14px; border-radius: 10px;
    background: rgba(16, 185, 129, 0.12); border: 1px solid rgba(16, 185, 129, 0.4);
    font-weight: 600;
  }}
  .alarm-card {{ padding: 12px 14px; border-radius: 10px; margin-bottom: 10px; border: 1px solid var(--border); background: var(--surface-2); }}
  .alarm-critical {{ border-left: 4px solid var(--err); }}
  .alarm-warn {{ border-left: 4px solid var(--warn); }}
  .alarm-head {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 6px; }}
  .alarm-metric {{ font-weight: 700; }}
  .alarm-vals {{ color: var(--muted); font-size: 13px; }}
  .alarm-msg {{ margin: 4px 0; font-size: 14px; }}
  .alarm-hint {{ margin: 4px 0 0 0; font-size: 12px; color: var(--muted); }}
  .badge {{
    display: inline-block; padding: 2px 8px; border-radius: 999px;
    font-size: 11px; font-weight: 700; letter-spacing: 0.03em;
  }}
  .badge-ok {{ background: rgba(16, 185, 129, 0.18); color: #34d399; }}
  .badge-err {{ background: rgba(239, 68, 68, 0.18); color: #f87171; }}
  .badge-na {{ background: rgba(245, 158, 11, 0.18); color: #fbbf24; }}
  .badge-sev {{ background: rgba(239, 68, 68, 0.22); color: #fca5a5; }}
  .badge-flat {{ background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 12px; }}
  .kpi-card {{
    background: var(--surface-2); border: 1px solid var(--border);
    border-radius: 12px; padding: 14px;
  }}
  .kpi-unavailable {{ border-color: rgba(245, 158, 11, 0.45); }}
  .kpi-title {{ font-size: 12px; color: var(--muted); margin-bottom: 6px; }}
  .kpi-value {{ font-size: 22px; font-weight: 800; margin-bottom: 6px; }}
  .val-na {{ color: var(--warn); }}
  .kpi-meta {{ min-height: 22px; margin-bottom: 6px; }}
  .kpi-source {{ font-size: 11px; color: var(--dim); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .chart-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; }}
  .chart-card {{ background: var(--surface-2); border: 1px solid var(--border); border-radius: 12px; padding: 12px; }}
  .chart-card h3 {{ margin: 0 0 8px 0; font-size: 13px; color: var(--text); }}
  .chart-svg {{ width: 100%; height: auto; display: block; }}
  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }}
  .mono-dim {{ color: var(--dim); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }}
  footer {{ color: var(--dim); font-size: 11px; text-align: center; margin-top: 12px; }}
</style>
</head>
<body>
<div class="container">
  <header class="header">
    <div>
      <h1>Fractalpus RSI Cockpit</h1>
      <div class="header-meta">
        Repo: <strong>{_esc(repo_name)}</strong> · Wave: <strong>{_esc(wave_label)}</strong>
        (prev: <strong>{_esc(prev_wave)}</strong>) · UTC: <strong>{_esc(generated_utc)}</strong>
      </div>
      <div class="header-meta">Receipt ID: <span class="mono-dim">{_esc(receipt_id)}</span></div>
    </div>
    <div class="header-badges">
      <div class="gauge">
        <div class="gauge-score">{_esc(score_text)}</div>
        <div class="gauge-label">{_esc(v_label)}</div>
      </div>
      <div class="sig-box">
        <div class="sig-status">{_esc(sig_status)}</div>
        <div>Alg: <span class="mono-dim">{_esc(sig_alg)}</span></div>
        <div>Key: <span class="mono-dim">{_esc(sig_key_id)}</span></div>
      </div>
    </div>
  </header>

  <section class="panel">
    <h2>In Plain English</h2>
    <div class="summary-grid">
      <div class="summary-item"><strong>What Sped Up</strong>{_esc(sped_up_text)}</div>
      <div class="summary-item"><strong>What Simplified</strong>{_esc(simplified_text)}</div>
      <div class="summary-item"><strong>Alarms Right Now</strong>{_esc(alarm_text)}</div>
    </div>
  </section>

  <section class="panel">
    <h2>Regression Alarms</h2>
    {alarms_html}
  </section>

  <section class="panel">
    <h2>Hero KPI Grid</h2>
    <div class="kpi-grid">{"".join(kpi_cards)}</div>
  </section>

  <section class="panel">
    <h2>Trajectory Charts</h2>
    <div class="chart-grid">
      <div class="chart-card">
        <h3>Release Cadence (min / tag gap, 10m threshold)</h3>
        {cadence_svg}
      </div>
      <div class="chart-card">
        <h3>Net LOC Simplification vs Churn</h3>
        {loc_svg}
      </div>
      <div class="chart-card">
        <h3>PR CI Latency (60s anti-bloat budget)</h3>
        {ci_svg}
      </div>
    </div>
  </section>

  <section class="panel">
    <h2>Live Fleet Health &amp; Telemetry Provenance</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Metric</th>
            <th>Current</th>
            <th>Previous</th>
            <th>Delta</th>
            <th>Direction</th>
            <th>Source</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {"".join(table_rows)}
        </tbody>
      </table>
    </div>
  </section>

  <footer>Generated locally by Fractalpus RSI Cockpit — zero CDN, zero external assets.</footer>
</div>
</body>
</html>
"""


def render_cockpit_markdown(receipt: Any, history: list[Any] | None = None) -> str:
    """Render a clean Markdown summary of the RSI cockpit receipt."""
    data = _as_dict(receipt)
    snapshot = _as_dict(data.get("snapshot"))
    metrics = _normalize_metrics(snapshot)
    deltas = _normalize_deltas(data)
    alarms = _normalize_alarms(data)
    history_items = _normalize_history(data, history)

    wave_label = str(data.get("wave_label") or snapshot.get("wave_label") or "unknown-wave")
    prev_wave = str(
        data.get("previous_wave_label") or snapshot.get("previous_wave_label") or "none"
    )
    repo_name = str(snapshot.get("repo_name") or data.get("repo_name") or "unknown-repo")
    generated_utc = str(data.get("generated_utc") or snapshot.get("captured_utc") or "UNAVAILABLE")
    verdict = str(data.get("compounding_verdict") or "insufficient_data")
    score_val = _to_float(data.get("compounding_score"))
    score_text = f"{score_val:.1f}" if score_val is not None else "N/A"
    sig_alg = str(data.get("signature_alg") or "none")
    sig_key_id = str(data.get("signing_key_id") or "none")
    unavailable_list = [str(x) for x in (data.get("unavailable_metrics") or [])]

    sped_up_text, simplified_text, alarm_text = _summarize_plain_english(
        deltas, alarms, unavailable_list
    )

    lines = [
        f"# Fractalpus RSI Cockpit — {wave_label}",
        "",
        f"- **Repo:** `{repo_name}`",
        f"- **Wave:** `{wave_label}` (previous: `{prev_wave}`)",
        f"- **Generated (UTC):** `{generated_utc}`",
        f"- **Compounding Index:** `{score_text}` (`{verdict}`)",
        f"- **Signature:** `{sig_alg}` (key: `{sig_key_id}`)",
        f"- **History Points:** `{len(history_items)}`",
        "",
        "## In Plain English",
        "",
        f"- **What sped up:** {sped_up_text}",
        f"- **What simplified:** {simplified_text}",
        f"- **Alarms right now:** {alarm_text}",
        "",
        "## Regression Alarms",
        "",
    ]
    if alarms:
        for alarm in alarms:
            sev = str(alarm.get("severity") or "warning").upper()
            metric_name = str(alarm.get("metric") or "unknown")
            observed = alarm.get("observed", "UNAVAILABLE")
            threshold = alarm.get("threshold", "n/a")
            msg = str(alarm.get("message") or "Regression detected.")
            lines.append(
                f"- **[{sev}]** `{metric_name}` — observed `{observed}` vs threshold `{threshold}`: {msg}"
            )
    else:
        lines.append("- All clear — 0 regression alarms")

    lines.extend(
        [
            "",
            "## Metrics & Provenance",
            "",
            "| Metric | Current | Previous | Delta | Direction | Source | Status |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    all_keys: list[str] = list(CANONICAL_METRICS)
    for k in metrics:
        if k not in all_keys:
            all_keys.append(k)

    for key in all_keys:
        m = metrics.get(key, {})
        d = deltas.get(key, {})
        val = m.get("value")
        status = str(m.get("status") or ("unavailable" if val is None else "ok")).lower()
        unit = str(m.get("unit") or "")
        source = str(m.get("source") or "unavailable")
        is_unavailable = (not m) or status == "unavailable" or val is None
        curr_text = "UNAVAILABLE" if is_unavailable else _format_number(val, unit)
        prev_val = d.get("previous")
        prev_text = "—" if prev_val is None else _format_number(prev_val, unit)
        delta_val = d.get("delta")
        delta_text = "—" if delta_val is None else str(delta_val)
        direction = str(d.get("direction") or "—")
        lines.append(
            f"| `{key}` | {curr_text} | {prev_text} | {delta_text} | {direction} | `{source}` | `{status}` |"
        )
    lines.append("")
    return "\n".join(lines)


def write_cockpit_reports(
    receipt: Any,
    *,
    reports_dir: Path | str,
    history: list[Any] | None = None,
) -> dict[str, Path]:
    """Write `rsi_cockpit_live.html` and `rsi_cockpit_live.md` as UTF-8 files."""
    target_dir = Path(reports_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    html_path = target_dir / "rsi_cockpit_live.html"
    md_path = target_dir / "rsi_cockpit_live.md"
    html_path.write_text(render_cockpit_html(receipt, history=history), encoding="utf-8")
    md_path.write_text(render_cockpit_markdown(receipt, history=history), encoding="utf-8")
    return {"html": html_path, "markdown": md_path}


def run_live_cockpit(
    repo_root: Path | str | None = None,
    *,
    shifts_dir: Path | str | None = None,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Collect live telemetry, compute/sign/append delta receipt, and write reports."""
    from .compounding_index import (
        append_wave_delta_jsonl,
        compute_wave_delta,
        load_wave_deltas_jsonl,
        sign_receipt,
        verify_receipt,
    )
    from .delta_auditor import collect_live_snapshot, collect_wave_history

    resolved_root = Path(repo_root or Path.cwd()).resolve()
    rsi_dir = resolved_root / ".ops" / "rsi"
    jsonl_path = rsi_dir / "wave_deltas.jsonl"
    key_path = rsi_dir / ".hmac_key"
    reports_dir = resolved_root / ".ops" / "reports"

    previous: Any = None
    if jsonl_path.exists():
        prior = load_wave_deltas_jsonl(jsonl_path)
        if prior:
            last = prior[-1]
            previous = getattr(last, "snapshot", None)
            if previous is None and isinstance(last, dict):
                previous = last.get("snapshot", last)
            elif previous is None:
                previous = last

    current = collect_live_snapshot(
        resolved_root,
        shifts_dir=shifts_dir,
        allow_network=allow_network,
    )
    wave_history = collect_wave_history(resolved_root)

    receipt = compute_wave_delta(current, previous=previous, wave_history=wave_history)
    receipt = sign_receipt(receipt, key_path=key_path)
    verified = bool(verify_receipt(receipt, key_path=key_path))
    append_wave_delta_jsonl(receipt, jsonl_path)

    paths = write_cockpit_reports(receipt, reports_dir=reports_dir, history=wave_history)
    receipt_dict = _as_dict(receipt)
    receipt_dict["verified"] = verified
    alarms = _normalize_alarms(receipt_dict)

    return {
        "receipt": receipt_dict,
        "paths": {
            "html": str(paths["html"]),
            "markdown": str(paths["markdown"]),
            "jsonl": str(jsonl_path),
        },
        "verified": verified,
        "alarm_count": len(alarms),
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the live RSI cockpit renderer."""
    parser = argparse.ArgumentParser(description="Generate Fractalpus live RSI cockpit reports.")
    parser.add_argument("--repo-root", default=None, help="Repository root path (default: cwd).")
    parser.add_argument("--shifts-dir", default=None, help="Optional shifts directory override.")
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="Disable network-backed telemetry collectors.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON result to stdout.",
    )
    args = parser.parse_args(argv)

    result = run_live_cockpit(
        repo_root=args.repo_root,
        shifts_dir=args.shifts_dir,
        allow_network=not args.no_network,
    )
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        paths = result["paths"]
        print(f"RSI cockpit updated: html={paths['html']} markdown={paths['markdown']}")
        print(f"Verified: {result['verified']} | Alarms: {result['alarm_count']}")
    return 0
