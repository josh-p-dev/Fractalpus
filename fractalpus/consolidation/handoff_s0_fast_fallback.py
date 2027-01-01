"""Fast, lossless S0-only shift-handoff fallback synthesizer.

Pure Python 3.10+ stdlib only. Used whenever live S2 synthesis is disabled,
unkeyed, timed out, or errors out, so shift rotations never stall or lose
verbatim Founder directives, runtime diagnostics, fleet state, or transcript
pointers.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

FALLBACK_MODE_S0_FAST_LOSSLESS = "s0_fast_lossless"
DEFAULT_S2_TIMEOUT_SECONDS = 45.0

__all__ = [
    "DEFAULT_S2_TIMEOUT_SECONDS",
    "FALLBACK_MODE_S0_FAST_LOSSLESS",
    "build_s0_fast_lossless_handoff",
]

_FLEET_KEY_TOKENS: tuple[str, ...] = (
    "fleet",
    "lane",
    "status",
    "dir",
    "directory",
    "worktree",
    "active_pr",
    "pr",
    "branch",
    "daemon",
    "child",
    "cid",
    "board",
    "issue",
    "epic",
)

_DECISION_KEY_TOKENS: tuple[str, ...] = (
    "decision",
    "ground_truth",
    "active_pr",
    "issue",
    "epic",
    "commit",
    "branch",
    "pr",
)

_EXCERPT_LIMIT = 240
_EVIDENCE_LIMIT = 400


def _excerpt(value: Any, limit: int = _EXCERPT_LIMIT) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _sanitize_reason(reason: str) -> str:
    cleaned = " ".join(str(reason or "").split())
    return cleaned or "unknown"


def _extract_line_range(s0: Mapping[str, Any]) -> tuple[int | None, int | None, int]:
    step_map = s0.get("step_index_map")
    if not isinstance(step_map, Sequence) or isinstance(step_map, (str, bytes)):
        return None, None, 0
    lines: list[int] = []
    for entry in step_map:
        if not isinstance(entry, Mapping):
            continue
        raw_line = entry.get("transcript_line")
        if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0:
            lines.append(raw_line)
    if not lines:
        return None, None, len(step_map)
    return min(lines), max(lines), len(step_map)


def _build_preserved_directives(s0: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_turns = s0.get("verbatim_user_turns")
    if not isinstance(raw_turns, Sequence) or isinstance(raw_turns, (str, bytes)):
        return []
    directives: list[dict[str, Any]] = []
    for turn in raw_turns:
        if not isinstance(turn, Mapping):
            continue
        raw_media = turn.get("media_attachments")
        media = (
            [str(m) for m in raw_media if str(m).strip()]
            if isinstance(raw_media, Sequence) and not isinstance(raw_media, (str, bytes))
            else []
        )
        directives.append(
            {
                "step_index": turn.get("step_index"),
                "created_at": str(turn.get("created_at") or ""),
                "text": str(turn.get("text") or ""),
                "media_attachments": media,
            }
        )
    return directives


def _build_behavioral_post_mortem(
    s0: Mapping[str, Any],
    clean_reason: str,
) -> list[dict[str, str]]:
    post_mortem: list[dict[str, str]] = []

    for err in s0.get("tool_errors") or []:
        if not isinstance(err, Mapping):
            continue
        step = err.get("step_index")
        err_reason = str(err.get("reason") or "tool_error").strip()
        post_mortem.append(
            {
                "failure_mode": f"Tool error at step {step} ({err_reason})",
                "evidence": _excerpt(err.get("text"), _EVIDENCE_LIMIT),
                "turn_1_upgrade": (
                    f"Inspect exact failure at step {step} ({err_reason}) and verify "
                    "preconditions before retrying the command/tool."
                ),
            }
        )

    for hd in s0.get("hook_denials") or []:
        if not isinstance(hd, Mapping):
            continue
        step = hd.get("step_index")
        tokens_raw = hd.get("tokens") or []
        tokens = (
            ", ".join(str(t) for t in tokens_raw if str(t).strip())
            if isinstance(tokens_raw, Sequence) and not isinstance(tokens_raw, (str, bytes))
            else str(tokens_raw)
        )
        label = f" ({tokens})" if tokens else ""
        post_mortem.append(
            {
                "failure_mode": f"Hook denial at step {step}{label}",
                "evidence": _excerpt(hd.get("text"), _EVIDENCE_LIMIT),
                "turn_1_upgrade": (
                    f"Respect guardrail{label} triggered at step {step} and route "
                    "mutations through the sanctioned lane/tier."
                ),
            }
        )

    for ed in s0.get("escaped_detections") or []:
        if not isinstance(ed, Mapping):
            continue
        step = ed.get("step_index")
        post_mortem.append(
            {
                "failure_mode": f"Escaped detection at step {step}",
                "evidence": _excerpt(ed.get("text"), _EVIDENCE_LIMIT),
                "turn_1_upgrade": (
                    f"Address the root cause of HUMAN_INTERVENTION_ESCAPED_DETECTION "
                    f"from step {step} before resuming autonomous execution."
                ),
            }
        )

    if not post_mortem:
        total_records = int(s0.get("total_records_harvested") or 0)
        post_mortem.append(
            {
                "failure_mode": "Clean harvest — no explicit runtime errors recorded",
                "evidence": (
                    f"Harvested {total_records} records cleanly with "
                    f"fallback_mode={FALLBACK_MODE_S0_FAST_LOSSLESS} (reason: {clean_reason})."
                ),
                "turn_1_upgrade": (
                    "Execute the Turn-1 checklist directly while preserving all "
                    "verbatim Founder directives in Section 1."
                ),
            }
        )

    return post_mortem


def _format_value_compact(value: Any, limit: int = _EXCERPT_LIMIT) -> str:
    if isinstance(value, str):
        return _excerpt(value, limit)
    try:
        serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except TypeError:
        serialized = str(value)
    return _excerpt(serialized, limit)


def _build_architectural_decisions(s0: Mapping[str, Any]) -> list[dict[str, str]]:
    decisions: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(decision: str, rationale: str) -> None:
        key = decision.strip().lower()
        if not key or key in seen:
            return
        seen.add(key)
        decisions.append({"decision": decision.strip(), "rationale": rationale.strip()})

    extra = s0.get("extra_context")
    if isinstance(extra, Mapping):
        for raw_key, raw_val in extra.items():
            key = str(raw_key)
            key_low = key.lower()
            if not raw_val:
                continue
            if key_low == "decisions" and isinstance(raw_val, Sequence) and not isinstance(raw_val, (str, bytes)):
                for item in raw_val:
                    if isinstance(item, Mapping):
                        dec = str(item.get("decision") or item.get("title") or "").strip()
                        rat = str(item.get("rationale") or item.get("reason") or "Recorded in extra_context.").strip()
                        if dec:
                            _add(dec, rat)
                    elif str(item).strip():
                        _add(_excerpt(item, 180), "Recorded in extra_context['decisions'].")
            elif any(tok in key_low for tok in _DECISION_KEY_TOKENS):
                _add(
                    f"Preserve {key}: {_format_value_compact(raw_val, 160)}",
                    f"Deterministically extracted from extra_context[{key!r}].",
                )

    anchors = s0.get("anchors")
    if isinstance(anchors, Mapping):
        for cat, vals in anchors.items():
            if not vals or not isinstance(vals, Sequence) or isinstance(vals, (str, bytes)):
                continue
            cat_str = str(cat)
            if cat_str.lower() in {"commits", "prs", "issues", "files", "urls", "cids", "branches"}:
                preview = ", ".join(str(v) for v in list(vals)[:8])
                suffix = f" (+{len(vals) - 8} more)" if len(vals) > 8 else ""
                _add(
                    f"Irreducible {cat_str} anchor set ({len(vals)})",
                    f"Retained verbatim from S0 anchor extraction: {preview}{suffix}.",
                )

    planner_actions = s0.get("planner_actions")
    if isinstance(planner_actions, Sequence) and not isinstance(planner_actions, (str, bytes)):
        for action in planner_actions:
            if not isinstance(action, Mapping):
                continue
            text = _excerpt(action.get("text"), 180)
            if not text:
                continue
            lower_text = text.lower()
            if any(
                kw in lower_text
                for kw in ("decid", "adopt", "keep ", "switched to", "commit ", "pr #", "issue #")
            ):
                step = action.get("step_index")
                _add(
                    f"Planner action at step {step}: {text}",
                    "Extracted deterministically from predecessor planner_actions.",
                )
                if len(decisions) >= 12:
                    break

    return decisions


def _build_rejected_dead_ends(s0: Mapping[str, Any]) -> list[dict[str, str]]:
    dead_ends: list[dict[str, str]] = []

    for err in s0.get("tool_errors") or []:
        if not isinstance(err, Mapping):
            continue
        step = err.get("step_index")
        reason = str(err.get("reason") or "tool_error").strip()
        dead_ends.append(
            {
                "path": f"Tool execution path at step {step} ({reason})",
                "why_rejected": _excerpt(err.get("text"), _EVIDENCE_LIMIT),
            }
        )

    for hd in s0.get("hook_denials") or []:
        if not isinstance(hd, Mapping):
            continue
        step = hd.get("step_index")
        tokens_raw = hd.get("tokens") or []
        tokens = (
            ", ".join(str(t) for t in tokens_raw if str(t).strip())
            if isinstance(tokens_raw, Sequence) and not isinstance(tokens_raw, (str, bytes))
            else str(tokens_raw)
        )
        suffix = f" ({tokens})" if tokens else ""
        dead_ends.append(
            {
                "path": f"Blocked action at step {step}{suffix}",
                "why_rejected": _excerpt(hd.get("text"), _EVIDENCE_LIMIT),
            }
        )

    return dead_ends


def _build_active_fleet_state(s0: Mapping[str, Any]) -> dict[str, Any]:
    raw_children = s0.get("active_child_cids")
    active_children = (
        [str(c) for c in raw_children if str(c).strip()]
        if isinstance(raw_children, Sequence) and not isinstance(raw_children, (str, bytes))
        else []
    )
    extra_raw = s0.get("extra_context")
    extra_ctx: dict[str, Any] = dict(extra_raw) if isinstance(extra_raw, Mapping) else {}
    fleet_entries: dict[str, Any] = {}
    for key, val in extra_ctx.items():
        if any(tok in str(key).lower() for tok in _FLEET_KEY_TOKENS):
            fleet_entries[str(key)] = val

    return {
        "active_child_cids": active_children,
        "fleet_entries": fleet_entries,
        "extra_context": extra_ctx,
    }


def _build_transcript_pointers(s0: Mapping[str, Any]) -> dict[str, Any]:
    first_line, last_line, step_count = _extract_line_range(s0)
    return {
        "transcript_dir": s0.get("transcript_dir"),
        "total_records_harvested": int(s0.get("total_records_harvested") or 0),
        "verbatim_user_turns_total": int(s0.get("verbatim_user_turns_total") or 0),
        "step_count": step_count,
        "first_line": first_line,
        "last_line": last_line,
        "anchor_digest": str(s0.get("anchor_digest") or ""),
        "truncated_fields_resolved_count": int(s0.get("truncated_fields_resolved_count") or 0),
    }


def _build_checklist(
    directives: list[dict[str, Any]],
    fleet_state: Mapping[str, Any],
    transcript_pointers: Mapping[str, Any],
    s0: Mapping[str, Any],
) -> list[str]:
    checklist: list[str] = []

    if directives:
        turn_refs = ", ".join(
            f"T{idx}(step {d.get('step_index')}): {_excerpt(d.get('text'), 80)!r}"
            for idx, d in enumerate(directives[:5], start=1)
        )
        more_note = f" (+{len(directives) - 5} more in Section 1)" if len(directives) > 5 else ""
        checklist.append(
            f"Verify all {len(directives)} preserved verbatim <USER_REQUEST> / Founder directives "
            f"in Section 1 before acting: {turn_refs}{more_note}."
        )
    else:
        checklist.append(
            "Confirm no explicit <USER_REQUEST> / Founder directives were missed in the source transcript."
        )

    active_children = fleet_state.get("active_child_cids") or []
    fleet_entries = fleet_state.get("fleet_entries") or {}
    if active_children or fleet_entries:
        parts: list[str] = []
        if active_children:
            parts.append(f"active_child_cids={len(active_children)} ({', '.join(active_children[:6])})")
        if fleet_entries:
            keys_preview = ", ".join(sorted(fleet_entries.keys())[:8])
            parts.append(f"extra_context fleet keys=[{keys_preview}]")
        checklist.append(
            "Reconcile active fleet / directory state from Section 4: " + "; ".join(parts) + "."
        )
    else:
        checklist.append("Confirm no active child CIDs or fleet/lane entries remain unowned.")

    first_line = transcript_pointers.get("first_line")
    last_line = transcript_pointers.get("last_line")
    line_span = (
        f"lines {first_line}-{last_line}"
        if first_line is not None and last_line is not None
        else "lines unavailable"
    )
    checklist.append(
        "Transcript pointers ready: "
        f"dir={transcript_pointers.get('transcript_dir') or 'unavailable'}, "
        f"records={transcript_pointers.get('total_records_harvested', 0)}, "
        f"turns={transcript_pointers.get('verbatim_user_turns_total', 0)}, "
        f"{line_span}."
    )

    err_count = len(s0.get("tool_errors") or [])
    hd_count = len(s0.get("hook_denials") or [])
    ed_count = len(s0.get("escaped_detections") or [])
    if err_count or hd_count or ed_count:
        checklist.append(
            "Address all recorded diagnostics in Section 2 on Turn 1: "
            f"tool_errors={err_count}, hook_denials={hd_count}, escaped_detections={ed_count}."
        )
    else:
        checklist.append(
            "No tool errors, hook denials, or escaped detections recorded; proceed directly on Turn 1."
        )

    return checklist


def build_s0_fast_lossless_handoff(
    s0: Mapping[str, Any],
    reason: str,
) -> dict[str, Any]:
    """Build a rich, lossless S0-backed shift handoff without waiting on live S2."""
    clean_reason = _sanitize_reason(reason)
    outgoing_cid = str(s0.get("outgoing_cid") or "")
    transcript_pointers = _build_transcript_pointers(s0)
    directives = _build_preserved_directives(s0)
    fleet_state = _build_active_fleet_state(s0)
    post_mortem = _build_behavioral_post_mortem(s0, clean_reason)
    decisions = _build_architectural_decisions(s0)
    dead_ends = _build_rejected_dead_ends(s0)
    checklist = _build_checklist(directives, fleet_state, transcript_pointers, s0)

    active_children = fleet_state["active_child_cids"]
    turns_total = int(transcript_pointers["verbatim_user_turns_total"])
    records_total = int(transcript_pointers["total_records_harvested"])
    transcript_dir = transcript_pointers["transcript_dir"] or "unavailable"
    anchor_digest = transcript_pointers["anchor_digest"] or "unavailable"

    executive_summary = (
        f"S0 fast lossless handoff for session {outgoing_cid} "
        f"(fallback_mode={FALLBACK_MODE_S0_FAST_LOSSLESS}, reason={clean_reason}). "
        f"Preserved {turns_total} verbatim Founder turns across {records_total} harvested records, "
        f"{len(active_children)} active child CIDs, transcript_dir={transcript_dir}, "
        f"anchor_digest={anchor_digest}."
    )

    return {
        "fallback_mode": FALLBACK_MODE_S0_FAST_LOSSLESS,
        "fallback_reason": clean_reason,
        "executive_summary": executive_summary,
        "behavioral_post_mortem": post_mortem,
        "architectural_decisions": decisions,
        "rejected_dead_ends": dead_ends,
        "live_state_and_checklist": checklist,
        "preserved_directives": directives,
        "active_fleet_state": fleet_state,
        "transcript_pointers": transcript_pointers,
    }
