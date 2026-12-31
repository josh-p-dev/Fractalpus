# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Fail-closed behavioral-delta verification gate for release cuts."""

from __future__ import annotations

import datetime
import json
import math
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .receipts import (
    load_latest_behavioral_delta_receipt,
    write_behavioral_delta_receipt,
)

CommandRunner = Callable[[Sequence[str], Path, float], tuple[int, str, str]]

_REGRESSION_STATUSES = {"fail", "failed", "error", "regression", "stale", "missing"}
MAX_REGRESSION_RATIO = 0.25
_HIGHER_IS_BETTER_METRICS = ("verified", "passed")
_LOWER_IS_BETTER_METRICS = ("failed", "missing", "errors", "latency_ms")


def evaluate_behavioral_regression(
    current_metrics: dict[str, Any],
    baseline_metrics: dict[str, Any] | None = None,
    *,
    max_regression_ratio: float = MAX_REGRESSION_RATIO,
) -> dict[str, Any]:
    """Flag any behavioral regression strictly exceeding ``max_regression_ratio`` (default 25%)."""
    if baseline_metrics is None:
        return {
            "ok": True,
            "regression_exceeded": False,
            "max_regression_ratio": max_regression_ratio,
            "flagged_metrics": [],
            "deltas": {},
        }

    if not isinstance(baseline_metrics, dict):
        return {
            "ok": False,
            "regression_exceeded": True,
            "max_regression_ratio": max_regression_ratio,
            "flagged_metrics": [
                {
                    "metric": "baseline_metrics",
                    "direction": "config",
                    "baseline": None,
                    "current": None,
                    "reason": "invalid_baseline_metrics",
                }
            ],
            "deltas": {},
        }

    if not isinstance(current_metrics, dict):
        return {
            "ok": False,
            "regression_exceeded": True,
            "max_regression_ratio": max_regression_ratio,
            "flagged_metrics": [
                {
                    "metric": "current_metrics",
                    "direction": "config",
                    "baseline": None,
                    "current": None,
                    "reason": "invalid_current_metrics",
                }
            ],
            "deltas": {},
        }

    if not baseline_metrics:
        return {
            "ok": True,
            "regression_exceeded": False,
            "max_regression_ratio": max_regression_ratio,
            "flagged_metrics": [],
            "deltas": {},
        }

    if (
        not isinstance(max_regression_ratio, (int, float))
        or isinstance(max_regression_ratio, bool)
        or not math.isfinite(max_regression_ratio)
        or max_regression_ratio < 0
    ):
        return {
            "ok": False,
            "regression_exceeded": True,
            "max_regression_ratio": max_regression_ratio,
            "flagged_metrics": [
                {
                    "metric": "max_regression_ratio",
                    "direction": "config",
                    "baseline": None,
                    "current": max_regression_ratio,
                    "reason": "invalid_max_regression_ratio",
                }
            ],
            "deltas": {},
        }

    flagged: list[dict[str, Any]] = []
    deltas: dict[str, float] = {}

    for key in _HIGHER_IS_BETTER_METRICS:
        cur = current_metrics.get(key)
        base = baseline_metrics.get(key)
        base_is_num = isinstance(base, (int, float)) and not isinstance(base, bool)
        cur_is_num = isinstance(cur, (int, float)) and not isinstance(cur, bool)
        if base is not None and (not base_is_num or not math.isfinite(base)):
            flagged.append(
                {
                    "metric": key,
                    "direction": "higher_is_better",
                    "baseline": base,
                    "current": cur,
                    "reason": "invalid_baseline_metric",
                }
            )
            continue
        if base_is_num and math.isfinite(base) and base > 0:
            if not cur_is_num or not math.isfinite(cur):
                flagged.append(
                    {
                        "metric": key,
                        "direction": "higher_is_better",
                        "baseline": base,
                        "current": cur,
                        "reason": "missing_or_non_finite_current_metric",
                    }
                )
                continue
            ratio = (base - cur) / float(base)
            deltas[key] = round(ratio, 4)
            if ratio > max_regression_ratio:
                flagged.append(
                    {
                        "metric": key,
                        "direction": "higher_is_better",
                        "baseline": base,
                        "current": cur,
                        "regression_ratio": round(ratio, 4),
                    }
                )

    for key in _LOWER_IS_BETTER_METRICS:
        cur = current_metrics.get(key)
        base = baseline_metrics.get(key)
        base_is_num = isinstance(base, (int, float)) and not isinstance(base, bool)
        cur_is_num = isinstance(cur, (int, float)) and not isinstance(cur, bool)
        if base is not None and (not base_is_num or not math.isfinite(base)):
            flagged.append(
                {
                    "metric": key,
                    "direction": "lower_is_better",
                    "baseline": base,
                    "current": cur,
                    "reason": "invalid_baseline_metric",
                }
            )
            continue
        if base_is_num and math.isfinite(base):
            if cur is None:
                if key in current_metrics:
                    flagged.append(
                        {
                            "metric": key,
                            "direction": "lower_is_better",
                            "baseline": base,
                            "current": cur,
                            "reason": "non_finite_current_metric",
                        }
                    )
                continue
            if not cur_is_num or not math.isfinite(cur):
                flagged.append(
                    {
                        "metric": key,
                        "direction": "lower_is_better",
                        "baseline": base,
                        "current": cur,
                        "reason": "non_finite_current_metric",
                    }
                )
                continue
            if base > 0:
                ratio = (cur - base) / float(base)
            else:
                ratio = float(cur) if cur > 0 else 0.0
            deltas[key] = round(ratio, 4)
            if ratio > max_regression_ratio:
                flagged.append(
                    {
                        "metric": key,
                        "direction": "lower_is_better",
                        "baseline": base,
                        "current": cur,
                        "regression_ratio": round(ratio, 4),
                    }
                )

    exceeded = len(flagged) > 0
    return {
        "ok": not exceeded,
        "regression_exceeded": exceeded,
        "max_regression_ratio": max_regression_ratio,
        "flagged_metrics": flagged,
        "deltas": deltas,
    }
_BARE_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z][A-Za-z0-9_-]*")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def sanitize_release_notes_text(text: str) -> str:
    """Scrub bare internal `@handles` from release notes and delta Markdown.

    Preserves email addresses (e.g. ``user@example.com``) and Markdown
    structure while ensuring zero bare internal agent handles (e.g.
    ``@worker``, ``@skeptic``, ``@verifier``, ``@l3-impl``) leak into
    published release notes.
    """
    if not text:
        return ""
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            cleaned_lines.append("")
            continue
        leading_len = len(line) - len(line.lstrip(" \t"))
        leading = line[:leading_len]
        body = _BARE_HANDLE_RE.sub("", line[leading_len:])
        body = _MULTI_SPACE_RE.sub(" ", body).strip()
        cleaned_lines.append(f"{leading}{body}" if body else "")
    return "\n".join(cleaned_lines)


def _resolve_cli_prefix() -> list[str]:
    binary = shutil.which("fractalpus")
    if binary:
        return [binary]
    return [sys.executable, "-m", "fractalpus"]


def _default_command_runner(
    cmd: Sequence[str],
    cwd: Path,
    timeout_seconds: float,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _parse_json_output(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, ValueError):
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def _is_regression_payload(payload: dict[str, Any]) -> bool:
    if payload.get("ok") is False:
        return True
    status = str(payload.get("status") or "").strip().lower()
    if status in _REGRESSION_STATUSES:
        return True
    regressions = payload.get("regressions")
    return isinstance(regressions, (list, dict)) and len(regressions) > 0


def _extract_cap_counts(payload: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    summary = payload.get("summary")
    if isinstance(summary, dict):
        for key in ("total", "verified", "passed", "failed", "missing", "skipped"):
            val = summary.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                counts[key] = val
    caps = payload.get("capabilities")
    if isinstance(caps, (list, dict)) and "total" not in counts:
        counts["total"] = len(caps)
    return counts


def _compute_organ_delta(
    *,
    capabilities: dict[str, Any],
    arch_map: dict[str, Any],
    cost: dict[str, Any],
    baseline: dict[str, Any] | None,
) -> dict[str, Any]:
    curr_caps = _extract_cap_counts(capabilities.get("payload") or {})
    curr_arch_ok = bool(arch_map.get("ok"))
    curr_cost_usd = (cost.get("payload") or {}).get("total_cost_usd")

    if not baseline:
        return {
            "baseline_found": False,
            "baseline_timestamp": None,
            "capabilities_current": curr_caps,
            "capabilities_delta": {},
            "arch_map_ok": curr_arch_ok,
            "arch_map_changed": False,
            "cost_total_usd": curr_cost_usd,
        }

    prev_caps_section = baseline.get("capabilities") if isinstance(baseline.get("capabilities"), dict) else {}
    prev_caps = _extract_cap_counts(prev_caps_section.get("payload") or {})
    cap_delta: dict[str, int] = {}
    for key in sorted(set(curr_caps) | set(prev_caps)):
        if key in curr_caps and key in prev_caps:
            diff = curr_caps[key] - prev_caps[key]
            if diff != 0:
                cap_delta[key] = diff

    prev_arch_section = baseline.get("arch_map") if isinstance(baseline.get("arch_map"), dict) else {}
    prev_arch_ok = bool(prev_arch_section.get("ok"))

    return {
        "baseline_found": True,
        "baseline_timestamp": baseline.get("timestamp"),
        "capabilities_current": curr_caps,
        "capabilities_delta": cap_delta,
        "arch_map_ok": curr_arch_ok,
        "arch_map_changed": curr_arch_ok != prev_arch_ok,
        "cost_total_usd": curr_cost_usd,
    }


@dataclass(frozen=True)
class BehavioralDeltaGateResult:
    """Structured provenance result from the behavioral-delta release gate."""

    ok: bool
    timestamp: str
    repo_root: str
    version: str | None = None
    previous_tag: str | None = None
    failure_reasons: list[str] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)
    arch_map: dict[str, Any] = field(default_factory=dict)
    cost: dict[str, Any] = field(default_factory=dict)
    organ_delta: dict[str, Any] = field(default_factory=dict)
    verified_live_delta_markdown: str = ""
    receipt_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def render_verified_live_delta_markdown(
    result: BehavioralDeltaGateResult | dict[str, Any],
) -> str:
    """Render a sanitized `### Verified Live Delta` Markdown block."""
    data = result.to_dict() if isinstance(result, BehavioralDeltaGateResult) else dict(result)
    ok = bool(data.get("ok"))
    status_label = "PASS" if ok else "FAIL"
    caps = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {}
    arch = data.get("arch_map") if isinstance(data.get("arch_map"), dict) else {}
    cost = data.get("cost") if isinstance(data.get("cost"), dict) else {}
    organ = data.get("organ_delta") if isinstance(data.get("organ_delta"), dict) else {}
    reasons = data.get("failure_reasons") if isinstance(data.get("failure_reasons"), list) else []

    caps_status = "PASS" if caps.get("ok") else "FAIL"
    arch_status = "PASS" if arch.get("ok") else "FAIL"
    cost_payload = cost.get("payload") if isinstance(cost.get("payload"), dict) else {}
    total_cost = cost_payload.get("total_cost_usd")
    cost_str = (
        f"${total_cost:.4f}"
        if isinstance(total_cost, (int, float))
        and not isinstance(total_cost, bool)
        and math.isfinite(total_cost)
        else "n/a"
    )

    lines: list[str] = [
        "### Verified Live Delta",
        "",
        f"- **Gate Status:** {status_label}",
        f"- **Capabilities (`--verify-live`):** {caps_status} (exit {caps.get('returncode', 'n/a')})",
        f"- **Architecture Map (`arch-map --check`):** {arch_status} (exit {arch.get('returncode', 'n/a')})",
        f"- **Cost Telemetry:** {cost_str} (exit {cost.get('returncode', 'n/a')})",
    ]

    if organ.get("baseline_found"):
        cap_delta = organ.get("capabilities_delta") or {}
        delta_text = (
            ", ".join(f"{k}: {v:+d}" for k, v in cap_delta.items())
            if cap_delta
            else "no change"
        )
        lines.append(f"- **Organ Behavioral Delta:** {delta_text} (vs baseline)")
    else:
        lines.append("- **Organ Behavioral Delta:** initial live baseline recorded")

    if reasons:
        lines.append("- **Failure Reasons:**")
        for reason in reasons:
            lines.append(f"  - {reason}")

    return sanitize_release_notes_text("\n".join(lines).rstrip() + "\n")


def run_behavioral_delta_gate(
    repo_root: Path,
    *,
    version: str | None = None,
    previous_tag: str | None = None,
    baseline_receipt: dict[str, Any] | None = None,
    runner: CommandRunner | None = None,
    timeout_seconds: float = 120.0,
    receipt_dir: str = ".ops/release_train",
    write_receipt_file: bool = True,
) -> BehavioralDeltaGateResult:
    """Execute the fail-closed behavioral-delta verification gate.

    Intended to run at release-cut / post-upgrade verification time, not
    during fast PR checks.
    """
    root = Path(repo_root).resolve()
    exec_cmd = runner if runner is not None else _default_command_runner
    cli_prefix = _resolve_cli_prefix()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        draft = BehavioralDeltaGateResult(
            ok=False,
            timestamp=now_iso,
            repo_root=str(root),
            version=version,
            previous_tag=previous_tag,
            failure_reasons=[f"invalid timeout_seconds: {timeout_seconds!r}"],
        )
        return BehavioralDeltaGateResult(
            ok=draft.ok,
            timestamp=draft.timestamp,
            repo_root=draft.repo_root,
            version=draft.version,
            previous_tag=draft.previous_tag,
            failure_reasons=draft.failure_reasons,
            verified_live_delta_markdown=render_verified_live_delta_markdown(draft),
            receipt_path="",
        )
    failure_reasons: list[str] = []

    # 1. capabilities --verify-live --json
    cap_cmd = [*cli_prefix, "capabilities", "--repo", str(root), "--verify-live", "--json"]
    cap_rc, cap_out, cap_err = exec_cmd(cap_cmd, root, timeout_seconds)
    cap_rc_ok = isinstance(cap_rc, int) and not isinstance(cap_rc, bool) and cap_rc == 0
    cap_payload = _parse_json_output(cap_out)
    cap_ok = cap_rc_ok and bool(cap_payload) and not _is_regression_payload(cap_payload)
    if not cap_ok:
        detail = (cap_err or cap_out).strip().splitlines()
        hint = detail[0][:200] if detail else f"exit {cap_rc}"
        if cap_rc_ok and not cap_payload:
            hint = "empty or invalid JSON payload"
        failure_reasons.append(f"capabilities --verify-live failed: {hint}")
    capabilities_record: dict[str, Any] = {
        "command": cap_cmd,
        "returncode": cap_rc,
        "ok": cap_ok,
        "payload": cap_payload,
        "stderr": cap_err.strip(),
    }

    # 2. arch-map --check --json
    arch_cmd = [*cli_prefix, "arch-map", "--repo-root", str(root), "--check", "--json"]
    arch_rc, arch_out, arch_err = exec_cmd(arch_cmd, root, timeout_seconds)
    arch_rc_ok = isinstance(arch_rc, int) and not isinstance(arch_rc, bool) and arch_rc == 0
    arch_payload = _parse_json_output(arch_out)
    arch_ok = arch_rc_ok and bool(arch_payload) and not _is_regression_payload(arch_payload)
    if not arch_ok:
        detail = (arch_err or arch_out).strip().splitlines()
        hint = detail[0][:200] if detail else f"exit {arch_rc}"
        if arch_rc_ok and not arch_payload:
            hint = "empty or invalid JSON payload"
        failure_reasons.append(f"arch-map --check failed: {hint}")
    arch_map_record: dict[str, Any] = {
        "command": arch_cmd,
        "returncode": arch_rc,
        "ok": arch_ok,
        "payload": arch_payload,
        "stderr": arch_err.strip(),
    }

    # 3. cost --json (non-blocking telemetry)
    cost_cmd = [*cli_prefix, "cost", "--repo", str(root), "--json"]
    cost_rc, cost_out, cost_err = exec_cmd(cost_cmd, root, timeout_seconds)
    cost_rc_ok = isinstance(cost_rc, int) and not isinstance(cost_rc, bool) and cost_rc == 0
    cost_payload = _parse_json_output(cost_out)
    cost_record: dict[str, Any] = {
        "command": cost_cmd,
        "returncode": cost_rc,
        "ok": cost_rc_ok,
        "payload": cost_payload,
        "stderr": cost_err.strip(),
    }

    # 4. Compare against previous behavioral-delta receipt baseline
    resolved_baseline = (
        baseline_receipt
        if baseline_receipt is not None
        else load_latest_behavioral_delta_receipt(root, receipt_dir=receipt_dir)
    )
    organ_delta = _compute_organ_delta(
        capabilities=capabilities_record,
        arch_map=arch_map_record,
        cost=cost_record,
        baseline=resolved_baseline,
    )

    if resolved_baseline and isinstance(resolved_baseline, dict):
        prev_caps_section = (
            resolved_baseline.get("capabilities")
            if isinstance(resolved_baseline.get("capabilities"), dict)
            else {}
        )
        prev_caps = _extract_cap_counts(prev_caps_section.get("payload") or {})
        curr_caps = _extract_cap_counts(cap_payload)
        regression_check = evaluate_behavioral_regression(curr_caps, prev_caps)
        organ_delta["behavioral_regression"] = regression_check
        if regression_check.get("regression_exceeded"):
            flagged_names = ", ".join(
                str(item.get("metric") or "unknown")
                for item in regression_check.get("flagged_metrics", [])
            )
            failure_reasons.append(
                f"behavioral regression exceeded threshold ({flagged_names})"
            )

    ok = len(failure_reasons) == 0
    draft = BehavioralDeltaGateResult(
        ok=ok,
        timestamp=now_iso,
        repo_root=str(root),
        version=version,
        previous_tag=previous_tag,
        failure_reasons=failure_reasons,
        capabilities=capabilities_record,
        arch_map=arch_map_record,
        cost=cost_record,
        organ_delta=organ_delta,
        verified_live_delta_markdown="",
        receipt_path="",
    )
    markdown = render_verified_live_delta_markdown(draft)
    receipt_path_str = ""
    final_result = BehavioralDeltaGateResult(
        ok=draft.ok,
        timestamp=draft.timestamp,
        repo_root=draft.repo_root,
        version=draft.version,
        previous_tag=draft.previous_tag,
        failure_reasons=draft.failure_reasons,
        capabilities=draft.capabilities,
        arch_map=draft.arch_map,
        cost=draft.cost,
        organ_delta=draft.organ_delta,
        verified_live_delta_markdown=markdown,
        receipt_path=receipt_path_str,
    )
    if write_receipt_file:
        saved_path = write_behavioral_delta_receipt(
            root,
            final_result.to_dict(),
            receipt_dir=receipt_dir,
        )
        final_result = BehavioralDeltaGateResult(
            ok=final_result.ok,
            timestamp=final_result.timestamp,
            repo_root=final_result.repo_root,
            version=final_result.version,
            previous_tag=final_result.previous_tag,
            failure_reasons=final_result.failure_reasons,
            capabilities=final_result.capabilities,
            arch_map=final_result.arch_map,
            cost=final_result.cost,
            organ_delta=final_result.organ_delta,
            verified_live_delta_markdown=final_result.verified_live_delta_markdown,
            receipt_path=str(saved_path),
        )
    return final_result
