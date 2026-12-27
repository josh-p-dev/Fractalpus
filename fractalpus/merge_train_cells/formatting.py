"""Human/compact summary formatting, queue filtering, and friction radar helpers for merge_train."""
from __future__ import annotations

from typing import Any, Sequence


def _format_human_summary(receipt: dict[str, Any]) -> str:
    sem_res_count = len(receipt.get("semantic_resolutions") or [])
    jev_drift = receipt.get("jev_drift_result")
    jev_drift_verdict = jev_drift.get("verdict") if isinstance(jev_drift, dict) else None
    jev_drift_label = jev_drift_verdict if jev_drift_verdict is not None else "none"
    lines = [
        f"merge_train status={receipt['status']} base={receipt['base']} branches={receipt['branches']}",
        f"  clean={receipt['clean_branches']} culprits={receipt['culprit_branches']}",
        f"  failure_stage={receipt['failure_stage']} risk_score={receipt['risk_score']} high_risk_files={receipt['high_risk_files']}",
        f"  ast_findings={len(receipt['ast_findings'])} test_returncode={receipt['test_returncode']} bisect_steps={receipt['bisect_steps']}",
        f"  leaked_worktrees={receipt['leaked_worktrees']} leaked_refs={receipt['leaked_refs']}",
        f"  semantic_resolutions={sem_res_count} jev_drift_verdict={jev_drift_label}",
    ]
    if receipt.get("immutable_rail_violations"):
        lines.append(f"  immutable_rail_violations={len(receipt['immutable_rail_violations'])}")
    if receipt.get("error_summary"):
        lines.append(f"  error={receipt['error_summary']}")
    return "\n".join(lines)


def _format_compact_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    """Return a compact JSON-serializable summary dict (<2KB) for a merge train receipt."""
    summary: dict[str, Any] = {
        "status": receipt.get("status"),
        "base": receipt.get("base"),
        "branch_count": len(receipt.get("branches") or []),
        "clean_count": len(receipt.get("clean_branches") or []),
        "culprit_count": len(receipt.get("culprit_branches") or []),
        "failure_stage": receipt.get("failure_stage"),
        "risk_score": receipt.get("risk_score", 0),
        "high_risk_count": len(receipt.get("high_risk_files") or []),
        "ast_findings_count": len(receipt.get("ast_findings") or []),
        "semantic_resolutions_count": len(receipt.get("semantic_resolutions") or []),
        "jev_drift_verdict": (
            receipt["jev_drift_result"].get("verdict")
            if isinstance(receipt.get("jev_drift_result"), dict)
            else None
        ),
        "test_returncode": receipt.get("test_returncode"),
        "bisect_steps": receipt.get("bisect_steps", 0),
        "leaked_worktrees": receipt.get("leaked_worktrees", 0),
        "leaked_refs": receipt.get("leaked_refs", 0),
    }
    if receipt.get("immutable_rail_violations"):
        summary["immutable_rail_violations_count"] = len(receipt["immutable_rail_violations"])
    err = receipt.get("error_summary")
    if err:
        summary["error_summary"] = str(err)[:200]
    return summary


def filter_queue_entries(
    entries: Sequence[dict[str, Any]],
    *,
    ready_only: bool = False,
) -> list[dict[str, Any]]:
    """Filter PR queue entries, optionally keeping only CI-green mergeable PRs."""
    if not ready_only:
        return list(entries)
    from ._common import _facade_attr, _load_train_autopilot

    ta = _facade_attr("_load_train_autopilot", _load_train_autopilot)()
    result: list[dict[str, Any]] = []
    for entry in entries:
        if str(entry.get("mergeable") or "").upper() != "MERGEABLE":
            continue
        if "ready" in entry:
            if not entry.get("ready"):
                continue
        elif "statusCheckRollup" in entry:
            rollup = entry.get("statusCheckRollup") or []
            if not rollup:
                continue
            if any(not ta._check_rollup_entry(item)[0] for item in rollup):
                continue
        else:
            continue
        result.append(entry)
    return result


def _format_queue_status(
    entries: Sequence[dict[str, Any]],
    *,
    ready_only: bool = False,
) -> str:
    """Format PR queue entries as compact human-readable lines."""
    from ._common import _facade_attr

    filtered = _facade_attr("filter_queue_entries", filter_queue_entries)(
        entries,
        ready_only=ready_only,
    )
    if not filtered:
        return "merge_train status: no ready PRs" if ready_only else "merge_train status: no open PRs"
    lines: list[str] = []
    for entry in filtered:
        num = entry.get("number")
        mergeable = entry.get("mergeable", "UNKNOWN")
        ready = entry.get("ready", False)
        head_sha = str(entry.get("head_sha") or entry.get("headRefOid") or "")[:8]
        reasons = entry.get("reasons") or []
        line = f"#{num} {mergeable} ready={ready} sha={head_sha}"
        if reasons:
            line += f" reasons={','.join(str(r) for r in reasons)}"
        lines.append(line)
    return "\n".join(lines)


def _format_friction_summary_line(signals: Any) -> str:
    """Format a concise summary line for red_pr_stalled and green_pr_starved signals."""
    from ._common import _facade_attr
    from .train_runner import _extract_pr_numbers

    extract_pr_numbers = _facade_attr("_extract_pr_numbers", _extract_pr_numbers)
    red_items = signals.get("red_pr_stalled") if isinstance(signals, dict) else []
    green_items = signals.get("green_pr_starved") if isinstance(signals, dict) else []
    red_list = red_items if isinstance(red_items, list) else []
    green_list = green_items if isinstance(green_items, list) else []
    red_nums = extract_pr_numbers(red_list)
    green_nums = extract_pr_numbers(green_list)
    red_str = ",".join(f"#{n}" for n in red_nums) if red_nums else "none"
    green_str = ",".join(f"#{n}" for n in green_nums) if green_nums else "none"
    return (
        f"friction_radar: red_pr_stalled={len(red_list)} ({red_str}) "
        f"green_pr_starved={len(green_list)} ({green_str})"
    )


_NON_FRICTION_COUNT_KEYS: frozenset[str] = frozenset({
    "emitted_alerts",
    "suppressed_alerts",
    "total",
    "alerts_emitted",
})


def _count_friction_alerts(result: Any) -> int:
    """Count total friction alerts from a friction-radar result dictionary."""
    if not isinstance(result, dict):
        return 0
    alerts = result.get("alerts")
    if isinstance(alerts, list):
        return len(alerts)
    alarms = result.get("alarms")
    if isinstance(alarms, list):
        return len(alarms)
    counts = result.get("counts")
    if isinstance(counts, dict):
        total = 0
        for key, val in counts.items():
            if key in _NON_FRICTION_COUNT_KEYS:
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                total += int(val)
        return total
    red = result.get("red_pr_stalled")
    green = result.get("green_pr_starved")
    return (len(red) if isinstance(red, list) else 0) + (len(green) if isinstance(green, list) else 0)


def _format_friction_radar_human(result: Any, total: int) -> str:
    """Format concise human-readable summary lines for friction-radar output."""
    if not isinstance(result, dict):
        return f"friction_radar: alerts={total}"
    from ._common import _facade_attr

    summary_line_fn = _facade_attr("_format_friction_summary_line", _format_friction_summary_line)
    lines = [f"friction_radar: alerts={total}"]
    if isinstance(result.get("red_pr_stalled"), list) or isinstance(result.get("green_pr_starved"), list):
        lines.append(summary_line_fn(result))
    elif isinstance(result.get("counts"), dict):
        parts = " ".join(f"{k}={v}" for k, v in sorted(result["counts"].items()))
        if parts:
            lines.append(f"  counts: {parts}")
    alerts = result.get("alerts")
    if isinstance(alerts, list):
        for alert in alerts:
            if isinstance(alert, dict):
                fc = alert.get("friction_class") or alert.get("kind") or "ALERT"
                pr_num = alert.get("pr_number", alert.get("pr"))
                target = f" pr=#{pr_num}" if pr_num is not None else ""
                lines.append(f"  - {fc}{target}")
    return "\n".join(lines)
