"""Rescue sniper command construction, stall re-checking, retirement, and parent escalation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from fractalpus.bus.reap_orphans import card_issue, card_worktree
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from ._common import (
    _CONFIRMED_NON_RUNNING_STATES,
    _append_jsonl,
    _f,
    _read_json,
    _reset_stall,
    _safe_inbox_cid,
    _utc_iso,
)
from .card_state import (
    _is_parent_in_rotation_grace,
    _is_standing_by_or_cos,
    _is_unknown_run_state,
    _latest_done_sentinel_ts,
    _worktree_has_recent_edits,
    detect_transcript_cancellation,
)


class _RescueMixin:
    """Stall re-check, rescue sniper launch, retire guard, and parent push escalation."""

    def _recheck_stall(
        self,
        card: dict[str, Any],
        age: float,
        lane_state: dict[str, Any],
        *,
        require_cancellation: bool = False,
    ) -> tuple[str, str]:
        """Re-read both CS and local evidence after slow Git/launch operations."""
        reset_fn = _f("_reset_stall", _reset_stall)
        read_json = _f("_read_json", _read_json)
        cw_fn = _f("card_worktree", card_worktree)
        ci_fn = _f("card_issue", card_issue)
        standing_fn = _f("_is_standing_by_or_cos", _is_standing_by_or_cos)
        detect_fn = _f("detect_transcript_cancellation", detect_transcript_cancellation)
        unknown_fn = _f("_is_unknown_run_state", _is_unknown_run_state)
        confirmed = _f("_CONFIRMED_NON_RUNNING_STATES", _CONFIRMED_NON_RUNNING_STATES)

        cid = card["cid"]
        live = self._live_state(cid)
        if live == "RUNNING":
            reset_fn(lane_state)
            return "skip_live_running", live
        path = Path(card["_card_path"])
        current = read_json(path, None)
        if not isinstance(current, dict):
            return "skip_unknown_run_state", live
        try:
            current_age, _ = self._transcript_silence_age(cid, path, current)
        except OSError:
            return "skip_unknown_run_state", live
        worktree = cw_fn(current)
        if (
            current_age < age
            or (current.get("cid") or current.get("conversation_id")) != cid
            or (
                current.get("run_state") != card.get("run_state")
                and str(current.get("run_state")).upper() in {"RUNNING", "RUN_STATE_RUNNING"}
            )
            or self._is_entry_completed_or_inactive(current)
            or standing_fn(current)
            or worktree != cw_fn(card)
            or ci_fn(current) != ci_fn(card)
            or (self.active_process_checker and self.active_process_checker(worktree))
            or (
                require_cancellation
                and not detect_fn(
                    self._resolve_transcript_path(cid, current)
                )["terminal_planner_canceled"]
            )
        ):
            reset_fn(lane_state)
            return "skip_fresh_activity", live
        if live not in confirmed or unknown_fn(current):
            return "skip_unknown_run_state", live
        return "", live

    def _collect_rescue_sniper_files(
        self,
        card: dict[str, Any],
        worktree: str | Path | None,
    ) -> list[str]:
        """Collect 1..20 valid repo-relative POSIX paths for `launch-sniper --sniper-file`."""
        sub = _f("subprocess", subprocess)
        silent_kwargs = _f("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)
        candidates: list[str] = []
        for key in ("sniper_files", "owned_globs"):
            raw = card.get(key)
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, str):
                        candidates.append(item)
        if not candidates and worktree:
            wt = Path(str(worktree))
            if wt.is_dir() and (wt / ".git").exists():
                try:
                    proc = sub.run(
                        ["git", "-C", str(wt), "--no-optional-locks", "status", "--porcelain", "-z"],
                        **silent_kwargs(),
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    proc.check_returncode()
                    if proc.stdout:
                        entries = proc.stdout.split("\0")
                        idx = 0
                        while idx < len(entries):
                            entry = entries[idx]
                            idx += 1
                            if len(entry) < 4:
                                continue
                            status_code = entry[:2]
                            rel = entry[3:]
                            if "R" in status_code or "C" in status_code:
                                if idx < len(entries):
                                    idx += 1
                            if rel:
                                candidates.append(rel)
                except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                    raise OSError("Could not inspect rescue worktree") from exc

        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_path in candidates:
            norm = raw_path.strip().replace("\\", "/")
            if not norm or norm.startswith("/") or ".." in Path(norm).parts:
                continue
            if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
                continue
            norm = norm.rstrip("/")
            if not norm or norm.lower() in seen:
                continue
            seen.add(norm.lower())
            cleaned.append(norm)
            if len(cleaned) >= 20:
                break
        return cleaned or ["README.md"]

    def _build_rescue_sniper_cmd(
        self,
        *,
        cid: str,
        card: dict[str, Any],
        worktree: str | Path,
        issue: Any,
        age: float,
    ) -> tuple[list[str], Path]:
        """Build a parser-valid `fractalpus bus launch-sniper` command and persist its brief."""
        safe_cid = _f("_safe_inbox_cid", _safe_inbox_cid)(cid)
        brief_path = self.repo_root / ".ops" / "autopilot" / "rescue_briefs" / f"rescue_{safe_cid}.md"
        rescue_prompt = (
            f"[HEARTBEAT-RESCUE] Take over stalled lane {cid} "
            f"(silent {int(age)}s) in existing worktree {worktree}"
            + (f" for issue #{issue}" if issue else "")
            + ". Inspect git status/diff, finish remaining work, and close out.\n"
        )
        if not self.dry_run:
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            brief_path.write_text(rescue_prompt, encoding="utf-8")

        sniper_files = self._collect_rescue_sniper_files(card, worktree)
        rescue_cmd = [
            "fractalpus",
            "bus",
            "launch-sniper",
            "--slot",
            f"rescue-{safe_cid[:32]}",
            "--title",
            f"[HEARTBEAT-RESCUE] {cid}",
            "--brief-file",
            str(brief_path),
            "--repo-root",
            str(worktree),
        ]
        for sf in sniper_files:
            rescue_cmd.extend(["--sniper-file", sf])
        epic = str(card.get("epic") or card.get("epic_issue") or "").strip()
        if issue:
            if epic:
                rescue_cmd.extend(["--epic", epic, "--issue", str(issue)])
            else:
                rescue_cmd.extend(["--standalone-issue", str(issue)])
        else:
            rescue_cmd.append("--no-gh-issue")
        parent_cid_for_rescue = str(
            card.get("parent_cid") or card.get("parent_conversation_id") or ""
        ).strip()
        if parent_cid_for_rescue:
            rescue_cmd.extend(["--parent-cid", parent_cid_for_rescue])
        return rescue_cmd, brief_path

    def _dispatch_parent_push_escalation(
        self,
        *,
        cid: str,
        parent_cid: str,
        age: float,
        signal: dict[str, Any],
    ) -> dict[str, Any]:
        """Escalate a rescued/canceled/idle child lane to its parent coordinator."""
        esc_reason = (
            signal["reason"]
            if signal["reason"]
            in {"planner_response_canceled", "step_was_canceled", "silent_idle"}
            else "stalled"
        )
        if signal["canceled"]:
            recommended_action = "respawn_canceled_child"
        elif signal["idle_silent"]:
            recommended_action = "rescue_idle_child"
        else:
            recommended_action = "rescue_stalled_child"
        push_payload: dict[str, Any] = {
            "event": "parent_push_escalation",
            "parent_cid": parent_cid,
            "child_cid": cid,
            "reason": esc_reason,
            "silence_age_sec": round(age, 1),
            "marker": signal["marker"],
            "recommended_action": recommended_action,
        }
        push_rc = 0
        push_transport = "dry_run"
        if not self.dry_run:
            if self.parent_push_dispatcher is not None:
                self.parent_push_dispatcher(parent_cid, push_payload)
                push_transport = "custom_dispatcher"
            else:
                routed_via_comms_v2 = False
                try:
                    import importlib

                    comms_router = importlib.import_module("fractalpus.comms.router")
                    send_comms_fn = getattr(comms_router, "send_comms_message", None)
                    if callable(send_comms_fn):
                        comms_res = send_comms_fn(
                            to=parent_cid,
                            kind="HEARTBEAT_ALERT",
                            message=json.dumps(push_payload, sort_keys=True),
                            payload=push_payload,
                            sender_cid=cid,
                            sender_role="heartbeat_supervisor",
                            ops_dir=self.repo_root / ".ops",
                        )
                        if comms_res is None:
                            routed_via_comms_v2 = True
                        elif isinstance(comms_res, dict):
                            has_error = bool(comms_res.get("error"))
                            routed_via_comms_v2 = bool(
                                (comms_res.get("ok") or comms_res.get("delivered"))
                                and not has_error
                            )
                        else:
                            routed_via_comms_v2 = bool(comms_res)
                    else:
                        send_env_fn = getattr(comms_router, "send_envelope", None)
                        if callable(send_env_fn):
                            env_res = send_env_fn(
                                recipient=parent_cid,
                                event="HEARTBEAT_ALERT",
                                payload=push_payload,
                            )
                            if isinstance(env_res, dict):
                                has_error = bool(env_res.get("error"))
                                routed_via_comms_v2 = bool(
                                    (env_res.get("ok") or env_res.get("delivered"))
                                    and not has_error
                                )
                            else:
                                routed_via_comms_v2 = True
                    if routed_via_comms_v2:
                        push_transport = "comms_v2"
                        push_rc = 0
                except Exception:
                    routed_via_comms_v2 = False

                if not routed_via_comms_v2:
                    push_cmd = [
                        "fractalpus",
                        "bus",
                        "send",
                        "--to",
                        parent_cid,
                        "--kind",
                        "HEARTBEAT_ALERT",
                        "--message",
                        json.dumps(push_payload, sort_keys=True),
                    ]
                    push_rc = self.subprocess_runner(push_cmd).returncode
                    push_transport = "bus_send"
            self._record_merkle(
                {
                    "action": "parent_push_escalation",
                    "parent_cid": parent_cid,
                    "child_cid": cid,
                    "reason": esc_reason,
                    "silence_age_sec": round(age, 1),
                    "marker": signal["marker"],
                    "recommended_action": recommended_action,
                    "transport": push_transport,
                    "returncode": push_rc,
                }
            )
        return {
            **push_payload,
            "dispatched": not self.dry_run,
            "transport": push_transport,
            "returncode": push_rc,
        }

    def _execute_rescue_and_retire(
        self,
        *,
        cid: str,
        card: dict[str, Any],
        worktree: Any,
        issue: Any,
        age: float,
        effective_silence: float,
        latest_child_done_ts_val: int | float,
        signal: dict[str, Any],
        live_state: str,
        lane_state: dict[str, Any],
        all_cards_by_cid: dict[str, dict[str, Any]],
        gov: dict[str, Any],
        now: float,
        refresh_card_fn: Callable[[dict[str, Any]], dict[str, Any]],
        inspect_descendants_fn: Callable[..., tuple[list[str], float]],
    ) -> dict[str, Any]:
        """Execute fail-safes, rescue sniper launch, guarded retirement, and parent escalation."""
        parent_grace_fn = _f("_is_parent_in_rotation_grace", _is_parent_in_rotation_grace)
        dirty_fn = _f("_worktree_has_recent_edits", _worktree_has_recent_edits)
        confirmed = _f("_CONFIRMED_NON_RUNNING_STATES", _CONFIRMED_NON_RUNNING_STATES)
        append_jsonl = _f("_append_jsonl", _append_jsonl)
        utc_iso = _f("_utc_iso", _utc_iso)
        sentinel_fn = _f("_latest_done_sentinel_ts", _latest_done_sentinel_ts)
        sub = _f("subprocess", subprocess)

        p_cid_check = str(
            card.get("parent_cid") or card.get("parent_conversation_id") or ""
        ).strip()
        if p_cid_check and parent_grace_fn(all_cards_by_cid.get(p_cid_check), now=now):
            return {
                "action": "skip_parent_rotation_grace",
                "cid": cid,
                "parent_cid": p_cid_check,
                "silence_age_sec": round(age, 1),
                "effective_silence_sec": round(effective_silence, 1),
                "latest_child_done_ts": latest_child_done_ts_val,
            }
        if dirty_fn(worktree, now=now):
            return {
                "action": "skip_dirty_worktree",
                "cid": cid,
                "silence_age_sec": round(age, 1),
                "effective_silence_sec": round(effective_silence, 1),
                "latest_child_done_ts": latest_child_done_ts_val,
                "worktree": worktree,
            }
        if not gov["can_spawn"]:
            return {
                "action": "defer_rescue_governor",
                "cid": cid,
                "silence_age_sec": round(age, 1),
                "effective_silence_sec": round(effective_silence, 1),
                "latest_child_done_ts": latest_child_done_ts_val,
                "governor": gov,
            }

        retire_cmd = [
            "fractalpus",
            "bus",
            "retire",
            "--cid",
            cid,
            "--no-recursive",
            "--archive",
        ]
        rescue_rc = 0
        retire_rc = 0
        rescue_skipped = False
        retire_skipped = False
        false_reap = False
        rescue_already_dispatched = bool(lane_state.get("rescue_dispatched_at"))
        confirmed_canceled_dead = (
            bool(signal.get("terminal_planner_canceled")) and live_state in confirmed
        )
        if not self.dry_run:
            if rescue_already_dispatched:
                rescue_rc = 0
                rescue_skipped = True
            elif worktree:
                try:
                    rescue_cmd, _brief_path = self._build_rescue_sniper_cmd(
                        cid=cid, card=card, worktree=worktree, issue=issue, age=age,
                    )
                except OSError as exc:
                    return {"action": "defer_rescue", "cid": cid, "reason": str(exc)}
                skip, live_state = self._recheck_stall(card, age, lane_state)
                if skip:
                    return {"action": skip, "cid": cid, "live_run_state": live_state}
                try:
                    rescue_rc = self.subprocess_runner(rescue_cmd).returncode
                except sub.TimeoutExpired:
                    rescue_rc = 124
                if rescue_rc == 0:
                    lane_state["rescue_dispatched_at"] = now
                    lane_state.pop("last_rescue_error_at", None)
                    lane_state.pop("last_rescue_returncode", None)
                else:
                    lane_state["rescue_failure_count"] = (
                        int(lane_state.get("rescue_failure_count", 0)) + 1
                    )
                    lane_state["last_rescue_error_at"] = now
                    lane_state["last_rescue_returncode"] = rescue_rc
            else:
                rescue_rc = -1
                rescue_skipped = True

            rescue_succeeded = rescue_already_dispatched or (
                not rescue_skipped and rescue_rc == 0
            )
            if rescue_succeeded or confirmed_canceled_dead:
                skip, live_state = self._recheck_stall(
                    card, age, lane_state, require_cancellation=not rescue_succeeded
                )
                if skip:
                    return {
                        "action": skip,
                        "cid": cid,
                        "live_run_state": live_state,
                        "rescue_returncode": rescue_rc,
                        "retire_skipped": True,
                    }
                try:
                    retire_rc = self.subprocess_runner(retire_cmd).returncode
                except sub.TimeoutExpired:
                    retire_rc = 124
                if retire_rc == 0:
                    lane_state["retired_at"] = now
                    lane_state["rescued_at"] = now
                    lane_state.pop("last_retire_error_at", None)
                    lane_state.pop("last_retire_returncode", None)
                    reap_audit_path = self.repo_root / ".ops" / "autopilot" / "reap_audit.jsonl"
                    append_jsonl(
                        reap_audit_path,
                        {
                            "ts": utc_iso(now),
                            "source": "heartbeat_supervisor",
                            "cid": cid,
                            "worktree": str(worktree or ""),
                            "live_run_state": live_state,
                            "rescue_returncode": rescue_rc,
                            "retire_returncode": retire_rc,
                            "confirmed_canceled_dead": confirmed_canceled_dead,
                            "silence_age_sec": round(age, 1),
                            "reason": signal["reason"],
                        },
                    )
                else:
                    lane_state["retire_failure_count"] = (
                        int(lane_state.get("retire_failure_count", 0)) + 1
                    )
                    lane_state["last_retire_error_at"] = now
                    lane_state["last_retire_returncode"] = retire_rc
            else:
                retire_rc = -1
                retire_skipped = True
            if not retire_skipped and retire_rc == 0:
                current = refresh_card_fn(card)
                _, done_ts = inspect_descendants_fn(cid, current, refresh=True)
                false_reap = (
                    bool(current.get("done"))
                    or str(current.get("status")).strip().lower() in {"done", "completed"}
                    or sentinel_fn(current) > 0
                    or (done_ts > 0 and self.clock() - done_ts < self.nudge_sec)
                )
            self._record_merkle(
                {
                    "action": "rescue_and_retire",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "issue": issue,
                    "rescue_returncode": rescue_rc,
                    "retire_returncode": retire_rc,
                    "false_reap": false_reap,
                }
            )

        parent_cid = str(
            card.get("parent_cid") or card.get("parent_conversation_id") or ""
        ).strip()
        parent_push_escalation: dict[str, Any] | None = None
        if parent_cid:
            parent_push_escalation = self._dispatch_parent_push_escalation(
                cid=cid, parent_cid=parent_cid, age=age, signal=signal,
            )

        event: dict[str, Any] = {
            "action": "rescue_and_retire",
            "cid": cid,
            "silence_age_sec": round(age, 1),
            "effective_silence_sec": round(effective_silence, 1),
            "latest_child_done_ts": latest_child_done_ts_val,
            "worktree": worktree,
            "issue": issue,
            "dry_run": self.dry_run,
            "rescue_returncode": rescue_rc,
            "rescue_skipped": rescue_skipped,
            "retire_returncode": retire_rc,
            "retire_skipped": retire_skipped,
            "false_reap": false_reap,
            "reason": signal["reason"],
            "marker": signal["marker"],
            "canceled": signal["canceled"],
            "idle_silent": signal["idle_silent"],
        }
        if parent_push_escalation is not None:
            event["parent_push_escalation"] = parent_push_escalation
        return event

    def _write_bus_inbox_entry(self, target_cid: str, record: dict[str, Any]) -> Path:
        """Append a durable JSONL message record to ``.ops/bus_inbox/<safe_cid>.jsonl``."""
        safe_cid = _f("_safe_inbox_cid", _safe_inbox_cid)(target_cid)
        append_jsonl = _f("_append_jsonl", _append_jsonl)
        inbox_path = self.repo_root / ".ops" / "bus_inbox" / f"{safe_cid}.jsonl"
        append_jsonl(inbox_path, record)
        return inbox_path

    def _send_bus_message(self, target_cid: str, kind: str, payload: dict[str, Any]) -> int:
        """Send a bus message via ``self.subprocess_runner``."""
        cmd = [
            "fractalpus",
            "bus",
            "send",
            "--to",
            target_cid,
            "--kind",
            kind,
            "--message",
            json.dumps(payload, sort_keys=True),
        ]
        proc = self.subprocess_runner(cmd)
        return int(getattr(proc, "returncode", 0) or 0)

    def _dispatch_child_auto_nudge(
        self,
        *,
        cid: str,
        idle_age_sec: float,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Auto-nudge a stalled child conversation via durable inbox write and bus send."""
        utc_iso = _f("_utc_iso", _utc_iso)
        record: dict[str, Any] = {
            **payload,
            "event": "child_auto_nudge",
            "target_cid": cid,
            "idle_age_sec": round(float(idle_age_sec), 1),
            "ts": utc_iso(self.clock()),
        }
        inbox_path: str | None = None
        transport = "dry_run"
        returncode = 0
        if not self.dry_run:
            written = self._write_bus_inbox_entry(cid, record)
            inbox_path = str(written)
            returncode = self._send_bus_message(cid, "HEARTBEAT_NUDGE", record)
            transport = "bus_send"
            self._record_merkle(
                {
                    "action": "child_auto_nudge",
                    "cid": cid,
                    "idle_age_sec": record["idle_age_sec"],
                    "transport": transport,
                    "returncode": returncode,
                }
            )
        return {
            **record,
            "dispatched": not self.dry_run,
            "transport": transport,
            "returncode": returncode,
            "inbox_path": inbox_path,
        }

    def _dispatch_dual_stall_escalation(
        self,
        *,
        cid: str,
        recipients: list[str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Escalate a dual-stalled lane to deduplicated parent/L0 recipients."""
        utc_iso = _f("_utc_iso", _utc_iso)
        deduped: list[str] = []
        seen: set[str] = set()
        for raw_rcpt in recipients:
            rcpt = str(raw_rcpt or "").strip()
            if rcpt and rcpt not in seen:
                seen.add(rcpt)
                deduped.append(rcpt)

        results: list[dict[str, Any]] = []
        overall_rc = 0
        record_base: dict[str, Any] = {
            **payload,
            "event": "dual_stall_escalation",
            "cid": cid,
            "ts": utc_iso(self.clock()),
        }
        if not self.dry_run:
            for rcpt in deduped:
                record = {**record_base, "recipient_cid": rcpt}
                inbox_path = str(self._write_bus_inbox_entry(rcpt, record))
                if self.parent_push_dispatcher is not None:
                    self.parent_push_dispatcher(rcpt, record)
                    transport = "custom_dispatcher"
                    rc = 0
                else:
                    rc = self._send_bus_message(rcpt, "HEARTBEAT_ALERT", record)
                    transport = "bus_send"
                if rc != 0 and overall_rc == 0:
                    overall_rc = rc
                results.append(
                    {
                        "recipient_cid": rcpt,
                        "transport": transport,
                        "returncode": rc,
                        "inbox_path": inbox_path,
                    }
                )
            self._record_merkle(
                {
                    "action": "dual_stall_escalation",
                    "cid": cid,
                    "recipients": deduped,
                    "returncode": overall_rc,
                }
            )
        return {
            **record_base,
            "recipients": deduped,
            "dispatched": not self.dry_run,
            "returncode": overall_rc,
            "results": results,
        }

    def _dispatch_cos_failover_alert(
        self,
        *,
        reason: str,
        recipients: list[str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Dispatch a ``[COS_FAILOVER_ALERT]`` to deduplicated L0/failover recipients."""
        utc_iso = _f("_utc_iso", _utc_iso)
        deduped: list[str] = []
        seen: set[str] = set()
        for raw_rcpt in recipients:
            rcpt = str(raw_rcpt or "").strip()
            if rcpt and rcpt not in seen:
                seen.add(rcpt)
                deduped.append(rcpt)

        results: list[dict[str, Any]] = []
        overall_rc = 0
        record_base: dict[str, Any] = {
            **payload,
            "event": "cos_failover_alert",
            "tag": "[COS_FAILOVER_ALERT]",
            "reason": reason,
            "ts": utc_iso(self.clock()),
        }
        if not self.dry_run:
            for rcpt in deduped:
                record = {**record_base, "recipient_cid": rcpt}
                inbox_path = str(self._write_bus_inbox_entry(rcpt, record))
                if self.parent_push_dispatcher is not None:
                    self.parent_push_dispatcher(rcpt, record)
                    transport = "custom_dispatcher"
                    rc = 0
                else:
                    rc = self._send_bus_message(rcpt, "COS_FAILOVER_ALERT", record)
                    transport = "bus_send"
                if rc != 0 and overall_rc == 0:
                    overall_rc = rc
                results.append(
                    {
                        "recipient_cid": rcpt,
                        "transport": transport,
                        "returncode": rc,
                        "inbox_path": inbox_path,
                    }
                )
            self._record_merkle(
                {
                    "action": "cos_failover_alert",
                    "tag": "[COS_FAILOVER_ALERT]",
                    "reason": reason,
                    "recipients": deduped,
                    "returncode": overall_rc,
                }
            )
        return {
            **record_base,
            "recipients": deduped,
            "dispatched": not self.dry_run,
            "returncode": overall_rc,
            "results": results,
        }

    def _dispatch_zombie_archive_retire(
        self,
        *,
        cid: str,
        done_age_sec: float,
    ) -> dict[str, Any]:
        """Archive a completed unarchived zombie conversation via guarded retire command."""
        sub = _f("subprocess", subprocess)
        cmd = [
            "fractalpus",
            "bus",
            "retire",
            "--conversation-id",
            cid,
            "--archive",
            "--no-recursive",
            "--no-reap-orphans",
            "--no-worktree-cleanup",
        ]
        returncode = 0
        if not self.dry_run:
            try:
                proc = self.subprocess_runner(cmd)
                returncode = int(getattr(proc, "returncode", 0) or 0)
            except sub.TimeoutExpired:
                returncode = 124
            self._record_merkle(
                {
                    "action": "archive_zombie_sweep",
                    "tag": "[ARCHIVE_ZOMBIE_SWEEP]",
                    "cid": cid,
                    "done_age_sec": round(float(done_age_sec), 1),
                    "command": cmd,
                    "returncode": returncode,
                }
            )
        return {
            "action": "archive_zombie_sweep",
            "tag": "[ARCHIVE_ZOMBIE_SWEEP]",
            "cid": cid,
            "done_age_sec": round(float(done_age_sec), 1),
            "command": cmd,
            "dry_run": self.dry_run,
            "dispatched": not self.dry_run,
            "returncode": returncode,
        }
