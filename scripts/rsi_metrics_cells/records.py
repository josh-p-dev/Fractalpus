"""Record construction, telemetry extraction, normalization, merging, and CID dedupe."""
from __future__ import annotations

import difflib
import math
from collections.abc import Mapping
from typing import Any

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _norm_level,
)
from scripts.rsi_metrics_cells.common import (
    _COMPLETED_STATUSES,
    _EXPLICIT_LEVELS,
    _STEPS_REASON_RE,
    _TERMINAL_STATUSES,
    _is_finite_nonneg_number,
    _is_valid_uuid_cid,
    _parse_iso_utc,
)


def _new_record(cid: str) -> dict[str, Any]:
    return {
        "conversation_id": cid,
        "slot": "",
        "title": "",
        "wave": "",
        "wave_explicit": False,
        "level": "",
        "role": "",
        "composable_role": "",
        "model": "",
        "model_source": "none",
        "launch_utc": "",
        "created_utc": "",
        "completed_utc": "",
        "handoff_utc": "",
        "status": "",
        "parent_conversation_id": "",
        "epic_issue": "",
        "goal_id": "",
        "ticket_issue": "",
        "issues": [],
        "has_done": False,
        "has_handoff": False,
        "has_pcp_card": False,
        "has_registry": False,
        "gh_issue_updated": None,
        "pr_url": "",
        "trigger_level": "",
        "trigger_reasons": [],
        "steps": None,
        "step_source": "none",
        "ops_steps": None,
        "strategy_steps": None,
        "compactions": None,
        "compaction_source": "none",
        "cost_usd": None,
        "tokens": None,
        "token_estimate": None,
        "token_estimate_source": "none",
        "has_transcript": False,
        "transcript_backfilled": False,
        "transcript_exit_codes": 0,
        "error_message_count": 0,
        "ci_caught": None,
        "ci_failed": None,
        "ci_passed": None,
        "accepted": None,
        "verification_passed": None,
        "verified": None,
        "verification_status": "",
        "wrong_effects": None,
        "reopens": None,
        "human_interventions": None,
        "open_tensions": [],
        "unresolved_tensions": [],
        "verified_receipts": [],
        "tags": [],
        "l3_children_count": None,
        "l3_subagents_count": None,
        "independent_verifier_used": None,
        "delegation_mode": "",
        "tier_escalated": None,
        "role_override_applied": None,
        "mast_failure_buckets": {},
    }


def _set_wave(rec: dict[str, Any], wave: str, *, explicit: bool = False) -> None:
    if not wave:
        return
    if wave != "root":
        rec["wave"] = wave
        rec["wave_explicit"] = True
    elif not rec["wave"]:
        rec["wave"] = "root"
        rec["wave_explicit"] = explicit


def _merge_unique_str_list(target: list[str], values: Any) -> None:
    if not isinstance(values, list):
        return
    seen = set(target)
    for item in values:
        if isinstance(item, str):
            s = item.strip()
            if s and s not in seen:
                target.append(s)
                seen.add(s)


def _merge_unique_int_list(target: list[int], values: Any) -> None:
    if not isinstance(values, list):
        return
    seen = set(target)
    for item in values:
        if isinstance(item, int) and not isinstance(item, bool) and item not in seen:
            target.append(item)
            seen.add(item)


def _extract_steps_from_reasons(reasons: list[str]) -> int | None:
    for text in reasons:
        m = _STEPS_REASON_RE.search(text)
        if m:
            return int(m.group(1))
    return None


def _merge_mast_buckets(target: dict[str, int], data: dict[str, Any]) -> None:
    raw_map = data.get("mast_failure_buckets")
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            key = str(k).strip()
            if key and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                target[key] = max(target.get(key, 0), v)
    elif isinstance(raw_map, list):
        for item in raw_map:
            if isinstance(item, str) and item.strip():
                key = item.strip()
                target[key] = target.get(key, 1)
    for list_key in ("mast_tags", "failure_buckets"):
        raw_list = data.get(list_key)
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, str) and item.strip():
                    key = item.strip()
                    target[key] = target.get(key, 1)
    for str_key in ("mast_failure_bucket", "failure_bucket", "mast_tag"):
        raw_str = data.get(str_key)
        if isinstance(raw_str, str) and raw_str.strip():
            key = raw_str.strip()
            target[key] = target.get(key, 1)


def _parse_nonneg_int_strict(value: Any) -> int | None:
    """Parse a non-negative integer while strictly rejecting booleans."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _canonicalize_goal_id(raw: Any) -> str:
    """Canonicalize issue/epic/goal identifiers so aliases deduplicate to one goal key."""
    if isinstance(raw, bool) or raw is None:
        return ""
    rem = str(raw).strip().lower()
    while rem:
        if rem.startswith("issue:"):
            rem = rem[6:].strip()
        elif rem.startswith(("epic:", "goal:")):
            rem = rem[5:].strip()
        elif rem.startswith("#"):
            rem = rem[1:].strip()
        else:
            break
    if not rem:
        return ""
    if rem.isdigit():
        return f"goal:{int(rem)}"
    return f"goal:{rem}"


def _is_accepted_goal_record(rec: Mapping[str, Any]) -> bool:
    """Return True only when a record is a completed DONE without negative acceptance signals."""
    if not rec.get("has_done"):
        return False
    status = str(rec.get("status") or "").strip().lower()
    if status not in _COMPLETED_STATUSES:
        return False
    if rec.get("ci_passed") is False:
        return False
    if rec.get("accepted") is False:
        return False
    if rec.get("verification_passed") is False:
        return False
    if rec.get("verified") is False:
        return False
    ver_status = str(rec.get("verification_status") or "").strip().lower()
    return ver_status not in {"fail", "failed", "error", "rejected", "blocked", "skipped", "unverified"}


def _extract_canonical_goals(rec: Mapping[str, Any]) -> set[str]:
    """Extract canonicalized goal keys from issues, falling back to goal_id or epic_issue."""
    issues = rec.get("issues") or []
    if issues:
        return {g for item in issues if (g := _canonicalize_goal_id(item))}
    goal_key = _canonicalize_goal_id(rec.get("goal_id"))
    if goal_key:
        return {goal_key}
    epic_key = _canonicalize_goal_id(rec.get("epic_issue"))
    if epic_key:
        return {epic_key}
    return set()


def _apply_optional_telemetry(rec: dict[str, Any], data: dict[str, Any]) -> None:
    if _is_finite_nonneg_number(data.get("steps")) and rec["step_source"] != "explicit":
        val = float(data["steps"])
        rec["steps"] = int(val) if val.is_integer() else val
        rec["step_source"] = "explicit"
    if _is_finite_nonneg_number(data.get("ops_steps")) and rec["ops_steps"] is None:
        rec["ops_steps"] = float(data["ops_steps"])
    if _is_finite_nonneg_number(data.get("strategy_steps")) and rec["strategy_steps"] is None:
        rec["strategy_steps"] = float(data["strategy_steps"])
    if _is_finite_nonneg_number(data.get("compactions")) and rec["compaction_source"] != "explicit":
        rec["compactions"] = float(data["compactions"])
        rec["compaction_source"] = "explicit"
    if _is_finite_nonneg_number(data.get("cost_usd")) and rec["cost_usd"] is None:
        rec["cost_usd"] = float(data["cost_usd"])
    if rec["tokens"] is None:
        tok_val: float | None = None
        if _is_finite_nonneg_number(data.get("total_tokens")):
            tok_val = float(data["total_tokens"])
        elif _is_finite_nonneg_number(data.get("tokens")):
            tok_val = float(data["tokens"])
        else:
            has_in = _is_finite_nonneg_number(data.get("input_tokens"))
            has_out = _is_finite_nonneg_number(data.get("output_tokens"))
            if has_in or has_out:
                tok_val = (float(data["input_tokens"]) if has_in else 0.0) + (
                    float(data["output_tokens"]) if has_out else 0.0
                )
        if tok_val is not None:
            rec["tokens"] = int(tok_val) if tok_val.is_integer() else tok_val
    if isinstance(data.get("ci_caught"), bool) and rec["ci_caught"] is None:
        rec["ci_caught"] = data["ci_caught"]
    if isinstance(data.get("ci_failed"), bool) and rec["ci_failed"] is None:
        rec["ci_failed"] = data["ci_failed"]
    if isinstance(data.get("ci_passed"), bool) and rec["ci_passed"] is None:
        rec["ci_passed"] = data["ci_passed"]

    if isinstance(data.get("goal_id"), str) and data["goal_id"].strip() and not rec.get("goal_id"):
        rec["goal_id"] = data["goal_id"].strip()

    for plural_key, singular_key in (
        ("wrong_effects", "wrong_effect"),
        ("reopens", "reopened"),
        ("human_interventions", "human_intervention"),
    ):
        parsed_cnt = _parse_nonneg_int_strict(data.get(plural_key))
        if parsed_cnt is not None:
            prev = rec.get(plural_key)
            rec[plural_key] = max(prev, parsed_cnt) if isinstance(prev, int) and not isinstance(prev, bool) else parsed_cnt
        elif isinstance(data.get(singular_key), bool):
            flag_val = 1 if data[singular_key] else 0
            prev = rec.get(plural_key)
            rec[plural_key] = max(prev, flag_val) if isinstance(prev, int) and not isinstance(prev, bool) else flag_val

    for acc_key in ("accepted", "verification_passed", "verified"):
        if isinstance(data.get(acc_key), bool) and rec.get(acc_key) is None:
            rec[acc_key] = data[acc_key]
    ver_status = data.get("verification_status")
    if isinstance(ver_status, str) and ver_status.strip() and not rec.get("verification_status"):
        rec["verification_status"] = ver_status.strip().lower()

    for count_key in ("l3_children_count", "l3_subagents_count"):
        raw_cnt = data.get(count_key)
        if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0:
            prev = rec.get(count_key)
            rec[count_key] = max(prev, raw_cnt) if isinstance(prev, int) else raw_cnt
    if isinstance(data.get("independent_verifier_used"), bool) and (
        rec["independent_verifier_used"] is None or data["independent_verifier_used"]
    ):
        rec["independent_verifier_used"] = data["independent_verifier_used"]
    dm = data.get("delegation_mode")
    if isinstance(dm, str) and dm.strip() and not rec["delegation_mode"]:
        rec["delegation_mode"] = dm.strip().lower()

    # Optional PILOT/MAST routing telemetry.
    if isinstance(data.get("tier_escalated"), bool) and rec["tier_escalated"] is None:
        rec["tier_escalated"] = data["tier_escalated"]
    elif isinstance(data.get("model_escalated"), bool) and rec["tier_escalated"] is None:
        rec["tier_escalated"] = data["model_escalated"]
    elif isinstance(data.get("escalated_from_tier"), str) and data["escalated_from_tier"].strip() and rec["tier_escalated"] is None:
        rec["tier_escalated"] = True

    if isinstance(data.get("role_override_applied"), bool) and rec["role_override_applied"] is None:
        rec["role_override_applied"] = data["role_override_applied"]
    elif isinstance(data.get("override_applied"), bool) and rec["role_override_applied"] is None:
        rec["role_override_applied"] = data["override_applied"]
    elif "role_override" in data and data["role_override"] is not None and rec["role_override_applied"] is None:
        ro_val = data["role_override"]
        if isinstance(ro_val, bool):
            rec["role_override_applied"] = ro_val
        elif isinstance(ro_val, str) and ro_val.strip():
            rec["role_override_applied"] = True

    _merge_mast_buckets(rec["mast_failure_buckets"], data)


def _set_status_with_precedence(rec: dict[str, Any], raw_status: Any) -> None:
    """Update status without allowing a non-terminal status to overwrite a terminal status."""
    if not isinstance(raw_status, str):
        return
    new_status = raw_status.strip().lower()
    if not new_status:
        return
    cur_status = str(rec.get("status") or "").strip().lower()
    if not cur_status or cur_status not in _TERMINAL_STATUSES or new_status in _TERMINAL_STATUSES:
        rec["status"] = new_status


def _set_level_with_precedence(rec: dict[str, Any], raw_level: Any) -> None:
    """Update level without allowing an empty/inferred level to overwrite an explicit L0..L3 level."""
    lvl = _norm_level(raw_level)
    if not lvl:
        return
    cur = _norm_level(rec.get("level"))
    if not cur or (cur not in _EXPLICIT_LEVELS and lvl in _EXPLICIT_LEVELS):
        rec["level"] = lvl


def _merge_records(dst: dict[str, Any], src: dict[str, Any]) -> None:
    """Conservatively merge telemetry from a near-miss duplicate record into the canonical record."""
    for flag in ("has_done", "has_handoff", "has_pcp_card", "has_registry"):
        dst[flag] = bool(dst.get(flag)) or bool(src.get(flag))
    _set_status_with_precedence(dst, src.get("status"))
    _set_level_with_precedence(dst, src.get("level"))

    for key in (
        "slot",
        "title",
        "role",
        "composable_role",
        "parent_conversation_id",
        "epic_issue",
        "goal_id",
        "ticket_issue",
        "pr_url",
        "trigger_level",
        "delegation_mode",
        "verification_status",
    ):
        if not dst.get(key) and src.get(key):
            dst[key] = src[key]

    if src.get("wave_explicit") and not dst.get("wave_explicit") and src.get("wave"):
        dst["wave"] = src["wave"]
        dst["wave_explicit"] = True
    elif not dst.get("wave") and src.get("wave"):
        dst["wave"] = src["wave"]

    # Model precedence: effective_model_arg wins over fallback sources.
    if src.get("model"):
        if src.get("model_source") == "effective_model_arg" and dst.get("model_source") != "effective_model_arg":
            dst["model"] = src["model"]
            dst["model_source"] = "effective_model_arg"
        elif dst.get("model_source") == "none":
            dst["model"] = src["model"]
            dst["model_source"] = src.get("model_source") or "model"

    # Timestamps: earliest start, latest end.
    for start_key in ("launch_utc", "created_utc"):
        s_dt = _parse_iso_utc(src.get(start_key))
        d_dt = _parse_iso_utc(dst.get(start_key))
        if s_dt is not None and (d_dt is None or s_dt < d_dt):
            dst[start_key] = src[start_key]
    for end_key in ("completed_utc", "handoff_utc"):
        s_dt = _parse_iso_utc(src.get(end_key))
        d_dt = _parse_iso_utc(dst.get(end_key))
        if s_dt is not None and (d_dt is None or s_dt > d_dt):
            dst[end_key] = src[end_key]

    _merge_unique_int_list(dst["issues"], src.get("issues"))
    for list_key in ("trigger_reasons", "open_tensions", "unresolved_tensions", "verified_receipts", "tags"):
        _merge_unique_str_list(dst[list_key], src.get(list_key))

    # Numeric telemetry: explicit > transcript > trigger_reason > none.
    src_rank = {"explicit": 3, "transcript": 2, "trigger_reason": 1, "none": 0}
    if src.get("steps") is not None and (
        dst.get("steps") is None
        or src_rank.get(str(src.get("step_source")), 0) > src_rank.get(str(dst.get("step_source")), 0)
    ):
        dst["steps"] = src["steps"]
        dst["step_source"] = src.get("step_source") or "explicit"
    if src.get("compactions") is not None and (
        dst.get("compactions") is None
        or src_rank.get(str(src.get("compaction_source")), 0) > src_rank.get(str(dst.get("compaction_source")), 0)
    ):
        dst["compactions"] = src["compactions"]
        dst["compaction_source"] = src.get("compaction_source") or "explicit"
    for num_key in ("ops_steps", "strategy_steps", "cost_usd", "tokens"):
        if dst.get(num_key) is None and src.get(num_key) is not None:
            dst[num_key] = src[num_key]
    if dst.get("token_estimate") is None and src.get("token_estimate") is not None:
        dst["token_estimate"] = src["token_estimate"]
        dst["token_estimate_source"] = src.get("token_estimate_source") or "none"

    for bool_key in (
        "gh_issue_updated",
        "ci_caught",
        "ci_failed",
        "ci_passed",
        "accepted",
        "verification_passed",
        "verified",
        "tier_escalated",
        "role_override_applied",
    ):
        if dst.get(bool_key) is None and isinstance(src.get(bool_key), bool):
            dst[bool_key] = src[bool_key]
    if isinstance(src.get("independent_verifier_used"), bool) and (
        dst.get("independent_verifier_used") is None or src["independent_verifier_used"]
    ):
        dst["independent_verifier_used"] = src["independent_verifier_used"]

    for cnt_key in ("l3_children_count", "l3_subagents_count", "wrong_effects", "reopens", "human_interventions"):
        s_val = src.get(cnt_key)
        d_val = dst.get(cnt_key)
        if isinstance(s_val, int) and not isinstance(s_val, bool):
            dst[cnt_key] = max(d_val, s_val) if isinstance(d_val, int) and not isinstance(d_val, bool) else s_val

    for bkey, bval in (src.get("mast_failure_buckets") or {}).items():
        if isinstance(bval, int) and bval > 0:
            dst["mast_failure_buckets"][bkey] = max(dst["mast_failure_buckets"].get(bkey, 0), bval)


def _dedupe_near_miss_truncated_cids(
    records: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    """Conservatively reconcile malformed/truncated CID typos sharing the exact same (wave, slot).

    Never merges two distinct valid 36-char UUIDs in the same slot (e.g. shift rotations).
    """
    groups: dict[tuple[str, str], list[str]] = {}
    for cid, rec in records.items():
        if cid.startswith("unlinked:"):
            continue
        wave = str(rec.get("wave") or "").strip()
        slot = str(rec.get("slot") or "").strip()
        if not wave or not slot:
            continue
        groups.setdefault((wave, slot), []).append(cid)

    to_delete: list[str] = []
    for (wave, slot), cids in sorted(groups.items()):
        if len(cids) < 2:
            continue
        valid_cids = [c for c in cids if _is_valid_uuid_cid(c)]
        invalid_cids = [c for c in cids if not _is_valid_uuid_cid(c)]
        if not valid_cids or not invalid_cids:
            continue
        for bad_cid in sorted(invalid_cids):
            bad_rec = records.get(bad_cid)
            if bad_rec is None:
                continue
            bad_parent = str(bad_rec.get("parent_conversation_id") or "").strip()
            bad_epic = str(bad_rec.get("epic_issue") or "").strip()
            best_cid: str | None = None
            best_score = -1.0
            for good_cid in sorted(valid_cids):
                good_rec = records[good_cid]
                good_parent = str(good_rec.get("parent_conversation_id") or "").strip()
                good_epic = str(good_rec.get("epic_issue") or "").strip()
                ratio = difflib.SequenceMatcher(None, bad_cid.lower(), good_cid.lower()).ratio()
                same_parent = bool(bad_parent and good_parent and bad_parent == good_parent)
                same_epic = bool(bad_epic and good_epic and bad_epic == good_epic)
                if ratio >= 0.90 or same_parent or same_epic:
                    score = ratio + (0.05 if same_parent else 0.0) + (0.02 if same_epic else 0.0)
                    if score > best_score:
                        best_score = score
                        best_cid = good_cid
            if best_cid is not None:
                _merge_records(records[best_cid], bad_rec)
                to_delete.append(bad_cid)
                warnings.append(f"merged_truncated_cid: {bad_cid} -> {best_cid} (wave={wave}, slot={slot})")

    for bad_cid in to_delete:
        records.pop(bad_cid, None)
