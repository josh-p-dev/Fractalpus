"""Scorecard generation, anonymization, rendering, and I/O for Ghost Hands Benchmark Crucible."""

from __future__ import annotations

import getpass
import json
import os
import re
import socket
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

REQUIRED_SCORECARD_KEYS = (
    "schema_version",
    "run_id",
    "timestamp_utc",
    "summary",
    "latency",
    "isolation",
    "cost_accounting",
    "scenarios",
    "privacy",
)


def _collect_home_variants() -> list[str]:
    """Collect deduplicated home directory string variants sorted longest-first."""
    variants: set[str] = set()
    try:
        home_path = Path.home()
        raw_homes = [str(home_path)]
        try:
            raw_homes.append(str(home_path.resolve()))
        except OSError:
            pass
    except RuntimeError:
        raw_homes = []

    for base in raw_homes:
        cleaned = base.strip().rstrip("\\/")
        if len(cleaned) < 2:
            continue
        variants.add(cleaned)
        variants.add(cleaned.replace("\\", "/"))
        variants.add(cleaned.replace("\\", "\\\\"))

    return sorted(variants, key=len, reverse=True)


def _collect_host_variants() -> list[str]:
    """Collect deduplicated hostname variants (length >= 2) sorted longest-first."""
    variants: set[str] = set()
    try:
        hostname = socket.gethostname().strip()
    except OSError:
        hostname = ""

    if len(hostname) >= 2:
        variants.add(hostname)
        if "." in hostname:
            short = hostname.split(".", 1)[0].strip()
            if len(short) >= 2:
                variants.add(short)

    return sorted(variants, key=len, reverse=True)


def _collect_user_variants() -> list[str]:
    """Collect deduplicated username variants (length >= 2) sorted longest-first."""
    variants: set[str] = set()
    candidates: list[str] = []
    try:
        candidates.append(getpass.getuser())
    except (OSError, KeyError):
        candidates.append("")
    candidates.append(os.environ.get("USER", ""))
    candidates.append(os.environ.get("USERNAME", ""))

    for candidate in candidates:
        cleaned = candidate.strip()
        if len(cleaned) >= 2:
            variants.add(cleaned)

    return sorted(variants, key=len, reverse=True)


def anonymize_text(text: str) -> str:
    """Replace local home directory, hostname, and username values with placeholders.

    Replacement ordering is strictly:
    1. Home directory variants -> ``<HOME>``
    2. Hostname variants -> ``<HOST>``
    3. Username variants -> ``<USER>``
    """
    if not text:
        return text

    result = text
    for val in _collect_home_variants():
        result = re.sub(re.escape(val), "<HOME>", result, flags=re.IGNORECASE)

    for val in _collect_host_variants():
        result = re.sub(re.escape(val), "<HOST>", result, flags=re.IGNORECASE)

    for val in _collect_user_variants():
        result = re.sub(re.escape(val), "<USER>", result, flags=re.IGNORECASE)

    return result


def anonymize_payload(obj: Any) -> Any:
    """Recursively anonymize strings in dicts, lists, and tuples while preserving scalars."""
    if isinstance(obj, str):
        return anonymize_text(obj)
    if isinstance(obj, (bool, int, float)) or obj is None:
        return obj
    if isinstance(obj, dict):
        return {
            (anonymize_text(k) if isinstance(k, str) else k): anonymize_payload(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [anonymize_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(anonymize_payload(item) for item in obj)
    return obj


def build_scorecard(run_result: dict[str, Any]) -> dict[str, Any]:
    """Construct a normalized, anonymized scorecard dict with all required keys."""
    scorecard: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_result.get("run_id", ""),
        "timestamp_utc": run_result.get("timestamp_utc", ""),
        "summary": run_result.get("summary", {}),
        "latency": run_result.get("latency", {}),
        "isolation": run_result.get("isolation", {}),
        "cost_accounting": run_result.get("cost_accounting", {}),
        "scenarios": run_result.get("scenarios", []),
        "privacy": run_result.get("privacy", {}),
    }
    return anonymize_payload(scorecard)


def _fmt_num(value: Any, decimals: int = 2) -> str:
    if isinstance(value, bool) or value is None:
        return "-"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.{decimals}f}"
    return str(value)


def _fmt_usd(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return "-"
    if isinstance(value, (int, float)):
        return f"${value:.6f}"
    return str(value)


def render_markdown_scorecard(scorecard: dict[str, Any]) -> str:
    """Render a scorecard dict as human-readable anonymized Markdown."""
    summary = scorecard.get("summary") or {}
    latency = scorecard.get("latency") or {}
    isolation = scorecard.get("isolation") or {}
    cost = scorecard.get("cost_accounting") or {}
    scenarios = scorecard.get("scenarios") or []
    privacy = scorecard.get("privacy") or {}

    lines: list[str] = [
        "# Ghost Hands Benchmark Crucible Scorecard",
        "",
        f"- **Run ID:** `{scorecard.get('run_id', '')}`",
        f"- **Timestamp (UTC):** `{scorecard.get('timestamp_utc', '')}`",
        f"- **Schema Version:** `{scorecard.get('schema_version', SCHEMA_VERSION)}`",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Status | `{summary.get('status', 'unknown')}` |",
        f"| Task Success Rate | {_fmt_num(summary.get('task_success_rate'), 4)} |",
        f"| Tasks Passed | {summary.get('tasks_passed', 0)}/{summary.get('tasks_total', 0)} |",
        f"| Steps Passed | {summary.get('steps_passed', 0)}/{summary.get('steps_total', 0)} |",
        "",
        "## Latency Percentiles (ms)",
        "",
        "| Stage | p50_ms | p95_ms | min_ms | max_ms | mean_ms | samples |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    for label, key in (
        ("Grounding", "grounding_latency_ms"),
        ("Action", "action_latency_ms"),
        ("Combined Step", "step_latency_ms"),
    ):
        stats = latency.get(key) or {}
        lines.append(
            f"| {label} "
            f"| {_fmt_num(stats.get('p50_ms'))} "
            f"| {_fmt_num(stats.get('p95_ms'))} "
            f"| {_fmt_num(stats.get('min_ms'))} "
            f"| {_fmt_num(stats.get('max_ms'))} "
            f"| {_fmt_num(stats.get('mean_ms'))} "
            f"| {stats.get('samples', 0)} |"
        )

    lines.extend(
        [
            "",
            "## Isolation",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Focus Stolen | {isolation.get('focus_stolen', 0)} |",
            f"| Leaked Processes | {isolation.get('leaked_processes', 0)} |",
            f"| Focus Probe Platform | `{isolation.get('focus_probe_platform', 'unknown')}` |",
            f"| Focus Probe Supported | {isolation.get('focus_probe_supported', False)} |",
            f"| Tracked PIDs Count | {isolation.get('tracked_pids_count', 0)} |",
            "",
            "## Cost Accounting",
            "",
            "### System-0 (Deterministic)",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| s0_deterministic_steps | {cost.get('s0_deterministic_steps', 0)} |",
            f"| s0_tokens | {cost.get('s0_tokens', 0)} |",
            f"| s0_cost_usd | {_fmt_usd(cost.get('s0_cost_usd', 0.0))} |",
            "",
            "### System-1 (Hosted Jev)",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| s1_hosted_jev_calls | {cost.get('s1_hosted_jev_calls', 0)} |",
            f"| s1_input_tokens | {cost.get('s1_input_tokens', 0)} |",
            f"| s1_output_tokens | {cost.get('s1_output_tokens', 0)} |",
            f"| s1_cost_usd | {_fmt_usd(cost.get('s1_cost_usd', 0.0))} |",
            f"| s1_provider | `{cost.get('s1_provider', '')}` |",
            "",
            "### Totals",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| total_cost_usd | {_fmt_usd(cost.get('total_cost_usd', 0.0))} |",
            f"| cost_per_task_usd | {_fmt_usd(cost.get('cost_per_task_usd', 0.0))} |",
            "",
        ]
    )

    honesty_note = cost.get("honesty_note", "")
    if honesty_note:
        lines.extend([f"> **Honesty Note:** {honesty_note}", ""])

    lines.extend(
        [
            "## Per-Scenario Breakdown",
            "",
            "| scenario_id | passed | steps | focus_stolen | leaked_processes |",
            "| --- | --- | --- | --- | --- |",
        ]
    )

    for scenario in scenarios:
        steps_passed = scenario.get("steps_passed", 0)
        steps_total = scenario.get("steps_total", 0)
        lines.append(
            f"| `{scenario.get('scenario_id', '')}` "
            f"| {scenario.get('passed', False)} "
            f"| {steps_passed}/{steps_total} "
            f"| {scenario.get('focus_stolen', 0)} "
            f"| {scenario.get('leaked_processes', 0)} |"
        )

    lines.extend(
        [
            "",
            "## Privacy",
            "",
            f"- **captures_local_only:** `{privacy.get('captures_local_only', True)}`",
            f"- **raw_captures_gitignored:** `{privacy.get('raw_captures_gitignored', True)}`",
            f"- **captures_dir:** `{privacy.get('captures_dir', '')}`",
            "",
        ]
    )

    return anonymize_text("\n".join(lines))


def write_scorecards(
    scorecard: dict[str, Any], output_dir: Path | str
) -> dict[str, Path]:
    """Write anonymized ``scorecard.json`` and ``scorecard.md`` to ``output_dir``."""
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    clean_scorecard = anonymize_payload(scorecard)
    json_path = out_path / "scorecard.json"
    md_path = out_path / "scorecard.md"

    json_text = json.dumps(clean_scorecard, indent=2, sort_keys=True, ensure_ascii=False)
    json_path.write_text(json_text + "\n", encoding="utf-8")

    md_text = render_markdown_scorecard(clean_scorecard)
    md_path.write_text(md_text, encoding="utf-8")

    return {"json": json_path, "markdown": md_path}


def load_scorecard(input_path: Path | str) -> dict[str, Any]:
    """Load, validate required keys, and anonymize a scorecard JSON file."""
    path = Path(input_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected scorecard JSON object in {path}, got {type(data).__name__}")  # noqa: TRY004

    missing = [key for key in REQUIRED_SCORECARD_KEYS if key not in data]
    if missing:
        raise ValueError(
            f"Scorecard in {path} is missing required keys: {', '.join(missing)}"
        )

    return anonymize_payload(data)
