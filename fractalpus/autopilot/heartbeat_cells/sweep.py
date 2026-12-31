"""Sweep graph construction, nudge execution, and `run_once` orchestration."""

from __future__ import annotations

import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any

from fractalpus.bus.reap_orphans import card_issue, card_worktree

from ._common import (
    _CONFIRMED_NON_RUNNING_STATES,
    _f,
    _read_json,
    _reset_stall,
    _utc_iso,
    _write_json_atomic,
)
from .card_state import (
    _extract_card_done_ts,
    _extract_explicit_child_done_ts,
    _format_done_ts,
    _inspect_lane_transcript,
    _is_standing_by_or_cos,
    _is_unknown_run_state,
    _parse_ts_epoch,
)
from .disk_hygiene_cell import DEFAULT_SWEEP_INTERVAL_SEC, reap_stale_scratch_dirs
from .feedback_intake_cell import (
    DEFAULT_FEEDBACK_INTAKE_INTERVAL_SEC,
    run_feedback_intake_tick,
)
from .governor import _jev_check_ambiguity, compute_repo_activity_fingerprint


class _SweepMixin:
    """Build active-lane adjacency graphs and execute a single supervisor sweep."""

    def _maybe_run_disk_hygiene(
        self,
        now: float,
        all_cards_by_cid: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Run the autonomic disk-hygiene reaper on cadence with fail-safe isolation."""
        interval = float(getattr(self, "disk_hygiene_interval_sec", DEFAULT_SWEEP_INTERVAL_SEC))
        last_run = getattr(self, "_last_disk_hygiene_ts", None)
        if last_run is not None and (now - float(last_run)) < interval:
            return {
                "ok": True,
                "skipped": True,
                "reason": "cadence",
                "interval_sec": interval,
            }
        cw_fn = _f("card_worktree", card_worktree)
        reap_fn = _f("reap_stale_scratch_dirs", reap_stale_scratch_dirs)
        active_worktrees: list[str] = []
        for card in all_cards_by_cid.values():
            wt = cw_fn(card)
            if wt:
                active_worktrees.append(str(wt))
        self._last_disk_hygiene_ts = now
        try:
            return reap_fn(
                repo_root=self.repo_root,
                active_worktrees=active_worktrees,
                dry_run=bool(self.dry_run),
                now_ts=now,
            )
        except Exception as exc:  # noqa: BLE001 - fail-safe isolation for heartbeat tick
            return {
                "ok": False,
                "dry_run": bool(self.dry_run),
                "error": str(exc),
            }

    def _maybe_run_feedback_intake(self, now: float) -> dict[str, Any]:
        """Run the autonomic feedback-intake cell on cadence with fail-safe isolation."""
        interval = float(
            getattr(self, "feedback_intake_interval_sec", DEFAULT_FEEDBACK_INTAKE_INTERVAL_SEC)
        )
        last_run = getattr(self, "_last_feedback_intake_ts", None)
        if last_run is not None and (now - float(last_run)) < interval:
            return {
                "ok": True,
                "skipped": True,
                "reason": "cadence",
                "interval_sec": interval,
            }
        tick_fn = _f("run_feedback_intake_tick", run_feedback_intake_tick)
        self._last_feedback_intake_ts = now
        try:
            return tick_fn(
                repo_root=self.repo_root,
                dry_run=bool(self.dry_run),
                now_ts=now,
            )
        except Exception as exc:  # noqa: BLE001 - fail-safe isolation for heartbeat tick
            return {
                "ok": False,
                "dry_run": bool(self.dry_run),
                "error": str(exc),
            }

    def _build_sweep_graph(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        cards: list[dict[str, Any]],
        *,
        deadline: float | None = None,
    ) -> tuple[dict[str, list[str]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Wire parent->children edges across active shift cards and manifests."""
        cw_fn = _f("card_worktree", card_worktree)
        inspect_fn = _f("_inspect_lane_transcript", _inspect_lane_transcript)
        read_json = _f("_read_json", _read_json)

        children_by_parent: dict[str, list[str]] = {}
        card_meta: dict[str, dict[str, Any]] = {}
        inactive_entries_by_cid: dict[str, dict[str, Any]] = {}

        for cid, all_card in all_cards_by_cid.items():
            parent_cid = str(
                all_card.get("parent_cid") or all_card.get("parent_conversation_id") or ""
            ).strip()
            if parent_cid and parent_cid != cid:
                children_by_parent.setdefault(parent_cid, [])
                if cid not in children_by_parent[parent_cid]:
                    children_by_parent[parent_cid].append(cid)

        for card in cards:
            cid = card["cid"]
            parent_cid = str(
                card.get("parent_cid") or card.get("parent_conversation_id") or ""
            ).strip()
            if parent_cid and parent_cid != cid:
                children_by_parent.setdefault(parent_cid, [])
                if cid not in children_by_parent[parent_cid]:
                    children_by_parent[parent_cid].append(cid)
            worktree = cw_fn(card)
            transcript_path = self._resolve_transcript_path(cid, card)
            age, source_path = self._transcript_silence_age(cid, Path(card["_card_path"]), card)
            signal = inspect_fn(card, transcript_path)
            card_meta[cid] = {
                "card": card,
                "worktree": worktree,
                "age": age,
                "source_path": source_path,
                "signal": signal,
            }

        # Seed manifest traversal from active cards only so retired/archived trees
        # are never repeatedly deep-scanned (O(active_cards)).
        manifest_queue: deque[dict[str, Any]] = deque(cards)
        processed_manifest_cids: set[str] = set()
        while manifest_queue:
            if deadline is not None and time.monotonic() >= deadline:
                break
            parent_card = manifest_queue.popleft()
            p_cid = str(parent_card.get("cid") or "").strip()
            if not p_cid or p_cid in processed_manifest_cids:
                continue
            processed_manifest_cids.add(p_cid)
            for child_entry in self._extract_manifest_children(parent_card):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                c_cid = child_entry["cid"]
                if not c_cid or c_cid == p_cid:
                    continue
                children_by_parent.setdefault(p_cid, [])
                if c_cid not in children_by_parent[p_cid]:
                    children_by_parent[p_cid].append(c_cid)
                if c_cid in card_meta:
                    continue
                if c_cid in inactive_entries_by_cid:
                    inactive_entries_by_cid[c_cid] = {
                        **inactive_entries_by_cid[c_cid],
                        **child_entry,
                    }
                    continue
                loaded_child: dict[str, Any] = {}
                child_card_path: Path | None = None
                raw_cp = child_entry.get("card_path") or child_entry.get("shift_card")
                if c_cid in all_cards_by_cid:
                    loaded_child = all_cards_by_cid[c_cid]
                    raw_existing_cp = loaded_child.get("_card_path")
                    if raw_existing_cp:
                        child_card_path = Path(str(raw_existing_cp))
                elif raw_cp and not self._is_entry_completed_or_inactive(child_entry):
                    resolved_cp = self._resolve_manifest_path(raw_cp, parent_card)
                    if resolved_cp is not None:
                        child_card_path = resolved_cp
                        data = read_json(resolved_cp, None)
                        if isinstance(data, dict):
                            loaded_child = data
                elif not self._is_entry_completed_or_inactive(child_entry):
                    candidate_cp = self.shifts_dir / f"{c_cid}.json"
                    if candidate_cp.is_file():
                        child_card_path = candidate_cp
                        data = read_json(candidate_cp, None)
                        if isinstance(data, dict):
                            loaded_child = data

                merged_child = {**loaded_child, **child_entry, "cid": c_cid}
                if child_card_path is not None:
                    merged_child["_card_path"] = str(child_card_path)
                if self._is_entry_completed_or_inactive(child_entry) or self._is_entry_completed_or_inactive(
                    merged_child
                ):
                    existing_inact = inactive_entries_by_cid.get(c_cid, {})
                    inactive_entries_by_cid[c_cid] = {**existing_inact, **merged_child}
                    continue

                c_worktree = cw_fn(merged_child)
                c_transcript = self._resolve_transcript_path(c_cid, merged_child)
                c_age, c_source = self._transcript_silence_age(
                    c_cid,
                    child_card_path if child_card_path is not None else Path(""),
                    merged_child,
                )
                c_signal = inspect_fn(merged_child, c_transcript)
                card_meta[c_cid] = {
                    "card": merged_child,
                    "worktree": c_worktree,
                    "age": c_age,
                    "source_path": c_source,
                    "signal": c_signal,
                }
                manifest_queue.append(merged_child)

        return children_by_parent, card_meta, inactive_entries_by_cid

    def _dispatch_nudge(
        self,
        *,
        cid: str,
        card: dict[str, Any],
        age: float,
        effective_silence: float,
        latest_child_done_ts_val: float,
        source_path: str,
        signal: dict[str, Any],
        lane_state: dict[str, Any],
        now: float,
    ) -> dict[str, Any]:
        """Run optional Jev check and emit/dispatch a HEARTBEAT_ALERT nudge."""
        jev_fn = _f("_jev_check_ambiguity", _jev_check_ambiguity)
        sub = _f("subprocess", subprocess)

        jev_info = (
            jev_fn(card, effective_silence)
            if self.use_jev
            else {"used_jev": False, "likely_stalled": True, "reason": "jev_disabled"}
        )
        if not jev_info.get("likely_stalled", True):
            return {
                "action": "skip_jev_not_stalled",
                "cid": cid,
                "silence_age_sec": round(age, 1),
                "effective_silence_sec": round(effective_silence, 1),
                "latest_child_done_ts": latest_child_done_ts_val,
                "jev": jev_info,
            }

        nudge_msg = (
            f"[HEARTBEAT-NUDGE] No transcript activity for {int(effective_silence)}s. "
            "Please report progress or close out."
        )
        cmd = [
            "fractalpus",
            "bus",
            "send",
            "--to",
            cid,
            "--kind",
            "HEARTBEAT_ALERT",
            "--message",
            nudge_msg,
        ]
        rc = 0
        if not self.dry_run:
            try:
                proc = self.subprocess_runner(cmd)
                rc = proc.returncode
            except sub.TimeoutExpired:
                rc = 124
            if rc == 0:
                lane_state["nudged_at"] = now
                lane_state["nudge_count"] = int(lane_state.get("nudge_count", 0)) + 1
                lane_state.pop("last_nudge_error_at", None)
                lane_state.pop("last_nudge_returncode", None)
            else:
                lane_state["nudge_failure_count"] = (
                    int(lane_state.get("nudge_failure_count", 0)) + 1
                )
                lane_state["last_nudge_error_at"] = now
                lane_state["last_nudge_returncode"] = rc
            self._record_merkle(
                {
                    "action": "nudge",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "returncode": rc,
                    "nudge_count": int(lane_state.get("nudge_count", 0)),
                    "reason": signal["reason"],
                    "marker": signal["marker"],
                    "canceled": signal["canceled"],
                    "idle_silent": signal["idle_silent"],
                }
            )
        return {
            "action": "nudge",
            "cid": cid,
            "silence_age_sec": round(age, 1),
            "effective_silence_sec": round(effective_silence, 1),
            "latest_child_done_ts": latest_child_done_ts_val,
            "dry_run": self.dry_run,
            "returncode": rc,
            "source": source_path,
            "jev": jev_info,
            "reason": signal["reason"],
            "marker": signal["marker"],
            "canceled": signal["canceled"],
            "idle_silent": signal["idle_silent"],
        }

    def run_once(self) -> dict[str, Any]:
        """Execute one supervisor sweep across all active shift cards."""
        assert self.state_path is not None
        assert self.governor is not None
        assert self.subprocess_runner is not None
        assert self.active_process_checker is not None

        read_json = _f("_read_json", _read_json)
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        utc_iso = _f("_utc_iso", _utc_iso)
        reset_fn = _f("_reset_stall", _reset_stall)
        parse_ts = _f("_parse_ts_epoch", _parse_ts_epoch)
        explicit_fn = _f("_extract_explicit_child_done_ts", _extract_explicit_child_done_ts)
        extract_done_fn = _f("_extract_card_done_ts", _extract_card_done_ts)
        fmt_done = _f("_format_done_ts", _format_done_ts)
        standing_fn = _f("_is_standing_by_or_cos", _is_standing_by_or_cos)
        unknown_fn = _f("_is_unknown_run_state", _is_unknown_run_state)
        confirmed = _f("_CONFIRMED_NON_RUNNING_STATES", _CONFIRMED_NON_RUNNING_STATES)
        ci_fn = _f("card_issue", card_issue)

        now = self.clock()
        fp = compute_repo_activity_fingerprint(self.repo_root, self.shifts_dir)
        all_cards_by_cid, cards = self._load_cards_snapshot()

        if len(cards) == 0:
            gov = self.governor.evaluate()
            disk_hygiene = self._maybe_run_disk_hygiene(now, all_cards_by_cid)
            feedback_intake = self._maybe_run_feedback_intake(now)
            if self._last_idle_fingerprint is not None and fp == self._last_idle_fingerprint:
                self._idle_streak += 1
                next_sleep = min(
                    float(self.idle_backoff_ceiling_sec),
                    max(1.0, float(self.interval)) * (2 ** min(self._idle_streak, 10)),
                )
                return {
                    "ok": True,
                    "idle": True,
                    "idle_short_circuited": True,
                    "idle_streak": self._idle_streak,
                    "next_sleep_sec": next_sleep,
                    "scanned_cards": 0,
                    "skipped_stale_history": 0,
                    "waiting_parents_protected": 0,
                    "post_child_done_grace_protected": 0,
                    "standing_by_protected": 0,
                    "false_reaps": 0,
                    "actions": [],
                    "stuck_swarm_events": [],
                    "governor": gov,
                    "disk_hygiene": disk_hygiene,
                    "feedback_intake": feedback_intake,
                    "dry_run": self.dry_run,
                }
            self._last_idle_fingerprint = fp
            self._idle_streak = 0
            return {
                "ok": True,
                "idle": True,
                "idle_short_circuited": False,
                "idle_streak": self._idle_streak,
                "next_sleep_sec": float(max(1, self.interval)),
                "scanned_cards": 0,
                "skipped_stale_history": 0,
                "waiting_parents_protected": 0,
                "post_child_done_grace_protected": 0,
                "standing_by_protected": 0,
                "false_reaps": 0,
                "actions": [],
                "stuck_swarm_events": [],
                "governor": gov,
                "disk_hygiene": disk_hygiene,
                "feedback_intake": feedback_intake,
                "dry_run": self.dry_run,
            }

        self._idle_streak = 0
        self._last_idle_fingerprint = None
        state: dict[str, Any] = read_json(self.state_path, {"lanes": {}})
        lanes: dict[str, Any] = state.setdefault("lanes", {})
        gov = self.governor.evaluate()
        actions: list[dict[str, Any]] = []
        skipped_stale_history = 0
        waiting_parents_protected = 0
        post_child_done_grace_protected = 0
        standing_by_protected = 0

        budget_sec = float(getattr(self, "sweep_budget_sec", 20.0))
        deadline = (time.monotonic() + budget_sec) if budget_sec > 0 else None
        budget_exceeded = False
        budget_skipped_cards = 0

        children_by_parent, card_meta, inactive_entries_by_cid = self._build_sweep_graph(
            all_cards_by_cid, cards, deadline=deadline
        )
        proc_check_cache: dict[str, bool] = {}

        def _has_active_proc(target_cid: str) -> bool:
            if target_cid not in proc_check_cache:
                wt = card_meta[target_cid]["worktree"]
                proc_check_cache[target_cid] = bool(self.active_process_checker(wt))  # type: ignore[misc]
            return proc_check_cache[target_cid]

        def _is_descendant_live(target_cid: str) -> bool:
            meta = card_meta.get(target_cid)
            if meta is None:
                return False
            sig = meta["signal"]
            if sig["canceled"]:
                return False
            child_age = meta["age"]
            if child_age < self.nudge_sec:
                return True
            if child_age < self.rescue_sec and not sig["idle_silent"]:
                return True
            return _has_active_proc(target_cid)

        def _refresh_card(entry: dict[str, Any]) -> dict[str, Any]:
            path = entry.get("_card_path")
            current = read_json(Path(path), None) if path else None
            return {**entry, **current} if isinstance(current, dict) else entry

        def _inspect_descendants(
            root_cid: str, root_card: dict[str, Any], *, refresh: bool = False
        ) -> tuple[list[str], float]:
            live: list[str] = []
            observed_at = self.clock() if refresh else now
            latest_ts = explicit_fn(root_card, observed_at)
            visited: set[str] = {root_cid}
            queue: deque[str] = deque(children_by_parent.get(root_cid, ()))
            while queue:
                desc_cid = queue.popleft()
                if desc_cid in visited:
                    continue
                visited.add(desc_cid)
                meta_desc = card_meta.get(desc_cid)
                if meta_desc is not None:
                    desc = meta_desc["card"]
                else:
                    desc = {
                        **all_cards_by_cid.get(desc_cid, {}),
                        **inactive_entries_by_cid.get(desc_cid, {}),
                    }
                if refresh:
                    desc = _refresh_card(desc)
                if meta_desc is None or self._is_entry_completed_or_inactive(desc):
                    done_ts = extract_done_fn(desc, observed_at)
                else:
                    if not refresh and _is_descendant_live(desc_cid):
                        live.append(desc_cid)
                    done_ts = explicit_fn(desc, observed_at)
                latest_ts = max(latest_ts, done_ts)
                for nxt in children_by_parent.get(desc_cid, ()):
                    if nxt not in visited:
                        queue.append(nxt)
            return sorted(live), latest_ts

        for idx, card in enumerate(cards):
            if deadline is not None and time.monotonic() >= deadline:
                budget_exceeded = True
                budget_skipped_cards = len(cards) - idx
                break
            cid = card["cid"]
            meta = card_meta[cid]
            worktree = meta["worktree"]
            issue = ci_fn(card)
            age = meta["age"]
            source_path = meta["source_path"]
            active_descendants, latest_child_done_ts = _inspect_descendants(cid, card)
            latest_child_done_ts_val = fmt_done(latest_child_done_ts)
            parent_last_activity = now - age
            effective_last_activity = (
                max(parent_last_activity, latest_child_done_ts)
                if latest_child_done_ts > 0.0
                else parent_last_activity
            )
            effective_silence = max(0.0, now - effective_last_activity)
            lane_state = lanes.setdefault(cid, {})
            dispatched_at = parse_ts(lane_state.get("rescue_dispatched_at"))
            if dispatched_at is not None and effective_last_activity > dispatched_at:
                reset_fn(lane_state)
            watch_age = effective_silence if latest_child_done_ts > 0.0 else age
            if self.max_watch_age_sec > 0 and watch_age > self.max_watch_age_sec:
                skipped_stale_history += 1
                continue
            signal = meta["signal"]
            if age < self.nudge_sec:
                reset_fn(lane_state)
                continue

            if standing_fn(card):
                reset_fn(lane_state)
                standing_by_protected += 1
                event = {
                    "action": "skip_standing_by",
                    "status": "standing_by",
                    "cid": cid,
                    "role": card.get("role"),
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue

            if active_descendants:
                reset_fn(lane_state)
                waiting_parents_protected += 1
                event = {
                    "action": "skip_waiting_on_active_child",
                    "status": "waiting_on_active_child",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "active_child_cids": active_descendants,
                }
                self._emit(event)
                actions.append(event)
                continue

            if latest_child_done_ts > 0.0 and effective_silence < self.nudge_sec:
                reset_fn(lane_state)
                post_child_done_grace_protected += 1
                waiting_parents_protected += 1
                event = {
                    "action": "skip_post_child_done_grace",
                    "status": "post_child_done_grace",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue

            if _has_active_proc(cid):
                reset_fn(lane_state)
                event = {
                    "action": "skip_active_subprocess",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "worktree": worktree,
                }
                self._emit(event)
                actions.append(event)
                continue

            live_state = self._live_state(cid)
            if live_state == "RUNNING":
                reset_fn(lane_state)
                event = {
                    "action": "skip_live_running",
                    "cid": cid,
                    "live_run_state": live_state,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue
            if (
                live_state == "UNKNOWN"
                or live_state.startswith("ERR(")
                or unknown_fn(card)
                or (
                    (worktree or lane_state.get("rescue_dispatched_at"))
                    and lane_state.get("nudged_at")
                    and live_state not in confirmed
                )
            ):
                event = {
                    "action": "skip_unknown_run_state",
                    "cid": cid,
                    "live_run_state": live_state or "UNKNOWN",
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue

            if not lane_state.get("nudged_at"):
                event = self._dispatch_nudge(
                    cid=cid,
                    card=card,
                    age=age,
                    effective_silence=effective_silence,
                    latest_child_done_ts_val=latest_child_done_ts_val,
                    source_path=source_path,
                    signal=signal,
                    lane_state=lane_state,
                    now=now,
                )
                self._emit(event)
                actions.append(event)
                continue

            if effective_silence >= self.rescue_sec and not lane_state.get("rescued_at"):
                event = self._execute_rescue_and_retire(
                    cid=cid,
                    card=card,
                    worktree=worktree,
                    issue=issue,
                    age=age,
                    effective_silence=effective_silence,
                    latest_child_done_ts_val=latest_child_done_ts_val,
                    signal=signal,
                    live_state=live_state,
                    lane_state=lane_state,
                    all_cards_by_cid=all_cards_by_cid,
                    gov=gov,
                    now=now,
                    refresh_card_fn=_refresh_card,
                    inspect_descendants_fn=_inspect_descendants,
                )
                self._emit(event)
                actions.append(event)

        actions.extend(self._check_red_zone_shift_rotations(all_cards_by_cid, state, now))
        disk_hygiene = self._maybe_run_disk_hygiene(now, all_cards_by_cid)
        feedback_intake = self._maybe_run_feedback_intake(now)

        if not self.dry_run:
            state["updated_at"] = utc_iso(now)
            write_atomic(self.state_path, state)

        return {
            "ok": True,
            "idle": False,
            "idle_short_circuited": False,
            "idle_streak": 0,
            "next_sleep_sec": float(max(1, self.interval)),
            "scanned_cards": len(cards),
            "skipped_stale_history": skipped_stale_history,
            "waiting_parents_protected": waiting_parents_protected,
            "post_child_done_grace_protected": post_child_done_grace_protected,
            "standing_by_protected": standing_by_protected,
            "false_reaps": sum(1 for event in actions if event.get("false_reap")),
            "budget_exceeded": budget_exceeded,
            "budget_skipped_cards": budget_skipped_cards,
            "actions": actions,
            "governor": gov,
            "disk_hygiene": disk_hygiene,
            "feedback_intake": feedback_intake,
            "dry_run": self.dry_run,
        }
