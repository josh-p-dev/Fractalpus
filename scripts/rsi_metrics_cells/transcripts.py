"""Transcript JSONL parsing, efficiency metrics, MAST derivation, and backfill."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from scripts.rsi_metrics_cells.common import (
    _COMPLETED_STATUSES,
    _DEFAULT_BRAIN_DIR,
    _FAILED_OR_BLOCKED_STATUSES,
    _TERMINAL_STATUSES,
    _is_finite_nonneg_number,
)


def _extract_nonzero_exit_code_count(entry: dict[str, Any]) -> int:
    """Count non-zero numeric exit_code markers in a transcript entry."""
    count = 0
    raw_ec = entry.get("exit_code")
    if isinstance(raw_ec, int) and not isinstance(raw_ec, bool) and raw_ec != 0:
        count += 1
    for sub_key in ("result", "metadata", "command_result"):
        sub = entry.get(sub_key)
        if isinstance(sub, dict):
            sub_ec = sub.get("exit_code")
            if isinstance(sub_ec, int) and not isinstance(sub_ec, bool) and sub_ec != 0:
                count += 1
    return count


def _parse_transcript_jsonl(transcript_path: Path, warnings: list[str], label: str) -> dict[str, Any] | None:
    """Parse Antigravity transcript.jsonl for honesty-ladder telemetry backfill."""
    try:
        raw_text = transcript_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        warnings.append(f"unreadable_transcript: {label} ({exc.__class__.__name__})")
        return None

    total_entries = 0
    malformed_lines = 0
    planner_responses = 0
    max_step_index: int | None = None
    compactions = 0
    error_messages = 0
    nonzero_exit_codes = 0
    has_explicit_tokens = False
    explicit_tokens_sum = 0.0
    total_chars = 0
    model_seen = ""

    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            entry = json.loads(s)
        except json.JSONDecodeError:
            malformed_lines += 1
            continue
        if not isinstance(entry, dict):
            continue
        total_entries += 1
        total_chars += len(s)

        etype = str(entry.get("type") or "").strip().upper()
        if etype == "PLANNER_RESPONSE":
            planner_responses += 1
        elif etype == "CHECKPOINT":
            compactions += 1
        elif etype == "ERROR_MESSAGE":
            error_messages += 1

        si = entry.get("step_index")
        if (
            isinstance(si, int)
            and not isinstance(si, bool)
            and si >= 0
            and (max_step_index is None or si > max_step_index)
        ):
            max_step_index = si

        nonzero_exit_codes += _extract_nonzero_exit_code_count(entry)

        if not model_seen and isinstance(entry.get("model"), str) and entry["model"].strip():
            model_seen = entry["model"].strip()

        has_in = _is_finite_nonneg_number(entry.get("input_tokens"))
        has_out = _is_finite_nonneg_number(entry.get("output_tokens"))
        if has_in or has_out:
            has_explicit_tokens = True
            explicit_tokens_sum += (float(entry["input_tokens"]) if has_in else 0.0) + (
                float(entry["output_tokens"]) if has_out else 0.0
            )

    if malformed_lines > 0:
        warnings.append(f"malformed_transcript_lines: {label} (count={malformed_lines})")

    if planner_responses > 0:
        steps = planner_responses
    elif max_step_index is not None:
        steps = max_step_index + 1
    else:
        steps = total_entries

    if has_explicit_tokens:
        token_estimate: int | float = int(explicit_tokens_sum) if explicit_tokens_sum.is_integer() else round(explicit_tokens_sum, 2)
        token_estimate_source = "transcript_tokens"
    else:
        token_estimate = total_chars // 4
        token_estimate_source = "estimated_char4"

    return {
        "steps": steps,
        "compactions": compactions,
        "token_estimate": token_estimate,
        "token_estimate_source": token_estimate_source,
        "error_message_count": error_messages,
        "transcript_exit_codes": nonzero_exit_codes,
        "model": model_seen,
    }


def _is_helium_low_model(model: Any) -> bool:
    """Return True when an explicit model slug targets the helium-low tier."""
    if not isinstance(model, str):
        return False
    norm = model.strip().lower()
    return "helium-low" in norm or "helium_low" in norm


def compute_efficiency_metrics(
    records: list[dict[str, Any]],
    *,
    preinvocation_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute v1.5.0 efficiency telemetry gauges from conversation records.

    Returns:
      - tool_calls_per_turn: average parallel tool calls per assistant turn (None if unavailable).
      - helium_low_pass_rate: completed / terminal for helium-low tier (None if no terminal samples).
      - low_tier_rework_rate: fraction of helium-low terminal runs requiring rework/escalation.
      - preinvocation_chars: total, count, avg, and delta character gauge for PreInvocation hooks.
    """
    total_tool_calls = 0.0
    total_turns = 0.0
    for rec in records:
        tc = rec.get("tool_calls")
        if _is_finite_nonneg_number(tc):
            total_tool_calls += float(tc)
        elif isinstance(rec.get("tool_calls_count"), (int, float)) and _is_finite_nonneg_number(rec.get("tool_calls_count")):
            total_tool_calls += float(rec["tool_calls_count"])
        turns = rec.get("assistant_turns")
        if not _is_finite_nonneg_number(turns):
            turns = rec.get("turns")
        if not _is_finite_nonneg_number(turns):
            turns = rec.get("steps")
        if _is_finite_nonneg_number(turns):
            total_turns += float(turns)
    tool_calls_per_turn: float | None = round(total_tool_calls / total_turns, 4) if total_turns > 0 else None

    hl_terminal = 0
    hl_completed = 0
    hl_rework = 0
    for rec in records:
        if not _is_helium_low_model(rec.get("model")):
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status not in _TERMINAL_STATUSES:
            continue
        hl_terminal += 1
        if status in _COMPLETED_STATUSES:
            hl_completed += 1
        reworked = (
            rec.get("tier_escalated") is True
            or status in _FAILED_OR_BLOCKED_STATUSES
            or int(rec.get("error_message_count") or 0) > 0
            or int(rec.get("transcript_exit_codes") or 0) > 0
        )
        if reworked:
            hl_rework += 1

    helium_low_pass_rate: float | None = round(hl_completed / hl_terminal, 4) if hl_terminal > 0 else None
    low_tier_rework_rate: float | None = round(hl_rework / hl_terminal, 4) if hl_terminal > 0 else None

    samples = preinvocation_samples or []
    pre_total = 0
    pre_delta = 0
    pre_count = 0
    per_hook: dict[str, int] = {}
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        chars_raw = sample.get("chars")
        if not _is_finite_nonneg_number(chars_raw):
            continue
        chars = int(chars_raw)
        hook_name = str(sample.get("hook") or "unknown").strip() or "unknown"
        pre_total += chars
        pre_count += 1
        per_hook[hook_name] = per_hook.get(hook_name, 0) + chars
        delta_raw = sample.get("delta")
        if isinstance(delta_raw, (int, float)) and not isinstance(delta_raw, bool) and math.isfinite(float(delta_raw)):
            pre_delta += int(delta_raw)

    preinvocation_chars: dict[str, Any] = {
        "total_chars": pre_total,
        "count": pre_count,
        "avg_chars": round(pre_total / pre_count, 2) if pre_count > 0 else 0.0,
        "delta_chars": pre_delta,
        "per_hook": per_hook,
    }

    return {
        "tool_calls_per_turn": tool_calls_per_turn,
        "helium_low_pass_rate": helium_low_pass_rate,
        "helium_low_terminal_count": hl_terminal,
        "helium_low_completed_count": hl_completed,
        "low_tier_rework_rate": low_tier_rework_rate,
        "preinvocation_chars": preinvocation_chars,
    }


def _derive_mast_failure_buckets(rec: dict[str, Any]) -> None:
    """Deterministically populate canonical MAST buckets (FM-1.1..FM-3.3) from observable signals.

    Explicitly recorded DONE.json buckets are always preserved.
    Taxonomy mapping:
      FM-1.1: Spec/metadata gap (unlinked synthetic conversation_id).
      FM-1.3: Step repetition / excessive compactions (>= 3 compactions).
      FM-1.5: Unaware of termination (timeout, or red handoff without DONE).
      FM-2.3: Task derailment (blocked, aborted, cancelled, or canceled).
      FM-2.4: Information withholding (completed DONE still carrying open_tensions).
      FM-2.5: Ignored input / runtime error messages in transcript.
      FM-2.6: Reasoning-action mismatch (non-zero command exit codes in transcript).
      FM-3.1: Premature termination (status failed or error).
      FM-3.2: Incomplete verification (ci_failed=True without ci_caught=True).
      FM-3.3: Incorrect verification (completed DONE with gh_issue_updated=False).
    """
    buckets: dict[str, int] = rec["mast_failure_buckets"]
    cid = str(rec.get("conversation_id") or "")
    status = str(rec.get("status") or "").strip().lower()
    compactions = rec.get("compactions")

    if cid.startswith("unlinked:"):
        buckets.setdefault("FM-1.1", 1)
    if _is_finite_nonneg_number(compactions) and float(compactions) >= 3.0:
        buckets.setdefault("FM-1.3", 1)
    if status == "timeout" or (rec.get("has_handoff") and not rec.get("has_done") and rec.get("trigger_level") == "red"):
        buckets.setdefault("FM-1.5", 1)
    if status in {"blocked", "aborted", "cancelled", "canceled"}:
        buckets.setdefault("FM-2.3", 1)
    if rec.get("has_done") and len(rec.get("open_tensions") or []) > 0:
        buckets.setdefault("FM-2.4", 1)
    if int(rec.get("error_message_count") or 0) > 0:
        buckets.setdefault("FM-2.5", int(rec["error_message_count"]))
    if int(rec.get("transcript_exit_codes") or 0) > 0:
        buckets.setdefault("FM-2.6", int(rec["transcript_exit_codes"]))
    if status in {"failed", "error"}:
        buckets.setdefault("FM-3.1", 1)
    if rec.get("ci_failed") is True and rec.get("ci_caught") is not True:
        buckets.setdefault("FM-3.2", 1)
    if rec.get("has_done") and status in _COMPLETED_STATUSES and rec.get("gh_issue_updated") is False:
        buckets.setdefault("FM-3.3", 1)


def _backfill_from_transcripts(
    records: dict[str, dict[str, Any]],
    brain_dir: Path | None,
    warnings: list[str],
) -> tuple[int, int]:
    """Backfill missing steps/compactions/token_estimate from Antigravity transcript.jsonl."""
    effective_brain_dir = brain_dir if brain_dir is not None else _DEFAULT_BRAIN_DIR
    found_count = 0
    backfilled_count = 0
    if not effective_brain_dir.exists() or not effective_brain_dir.is_dir():
        return found_count, backfilled_count

    for cid, rec in records.items():
        if not cid or cid.startswith("unlinked:"):
            continue
        t_path = effective_brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not t_path.is_file():
            continue
        parsed = _parse_transcript_jsonl(t_path, warnings, cid)
        if parsed is None:
            continue
        found_count += 1
        rec["has_transcript"] = True
        rec["error_message_count"] = parsed["error_message_count"]
        rec["transcript_exit_codes"] = parsed["transcript_exit_codes"]

        backfilled = False
        if rec["steps"] is None and rec["step_source"] != "explicit":
            rec["steps"] = parsed["steps"]
            rec["step_source"] = "transcript"
            backfilled = True
        if rec["compactions"] is None and rec["compaction_source"] != "explicit":
            rec["compactions"] = parsed["compactions"]
            rec["compaction_source"] = "transcript"
            backfilled = True
        if rec["tokens"] is None and rec["token_estimate"] is None:
            rec["token_estimate"] = parsed["token_estimate"]
            rec["token_estimate_source"] = parsed["token_estimate_source"]
            backfilled = True
        if not rec["model"] and parsed["model"]:
            rec["model"] = parsed["model"]
            rec["model_source"] = "transcript"
        rec["transcript_backfilled"] = backfilled
        if backfilled:
            backfilled_count += 1

    return found_count, backfilled_count
