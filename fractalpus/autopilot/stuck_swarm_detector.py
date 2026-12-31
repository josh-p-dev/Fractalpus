"""Deterministic stuck-swarm detector, CoS failover alerter, and zombie archive sweeper.

Covers three operational failure families:
1. Stalled active conversations (``IDLE`` / ``RUN_STATE_IDLE`` without ``DONE.json``):
   - Auto-nudge after ``nudge_threshold_sec`` (default 120s).
   - Escalate to parent and primary ``@l0`` after ``escalate_threshold_sec`` (default 240s).
2. Unmerged GREEN PR backlog & wedged Chief of Staff (CoS):
   - Emit ``[COS_FAILOVER_ALERT]`` to both ``@l0`` and L0 #4 / failover L0 CIDs.
3. Completed unarchived zombie conversations:
   - Sweep with ``fractalpus bus retire --archive --no-recursive --no-reap-orphans
     --no-worktree-cleanup`` after ``zombie_archive_age_sec`` (default 300s).
   - Hard safety guard: NEVER retire pinned cards, ``L0``/``L1`` lanes, or recent completions.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from fractalpus.autopilot.fast_boot_watchdog import scan_boot_stalls
from fractalpus.bus.reap_orphans import card_issue, card_worktree
from fractalpus.subprocess_utils import (
    resolve_windowless_fractalpus_cli_cmd,
    windows_silent_subprocess_kwargs,
)

from .heartbeat_cells._common import (
    IDLE_STATE_VALUES,
    _append_jsonl,
    _read_json,
    _safe_inbox_cid,
    _utc_iso,
    _write_json_atomic,
)
from .heartbeat_cells.card_state import (
    _extract_card_done_ts,
    _is_card_inactive,
    _latest_done_sentinel_ts,
    _parse_ts_epoch,
    resolve_default_shifts_dir,
)

_MIN_GH_TIMEOUT_SEC: float = 30.0
_PASSING_CONCLUSIONS: frozenset[str] = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_PASSING_STATES: frozenset[str] = frozenset({"SUCCESS", "COMPLETED"})
_RUNNING_STATES: frozenset[str] = frozenset({"RUNNING", "RUN_STATE_RUNNING"})
_FAILOVER_L0_MARKERS: tuple[str, ...] = (
    "l0_4",
    "l0-4",
    "l0#4",
    "#4",
    "release",
    "velocity",
    "rsi",
)
_COS_TOKEN_RE = re.compile(r"(?:^|[^a-z0-9])@?cos(?:$|[^a-z0-9])")


def resolve_gh_timeout_seconds(default: float = 30.0) -> float:
    """Resolve the timeout for ``gh``/CLI subprocess calls with a hard 30s floor.

    Uses a defensive lazy import from ``fractalpus.autopilot.immortality`` when
    available, honors ``FRACTALPUS_GH_TIMEOUT_SEC`` even when that module is
    absent, and always enforces ``>= 30.0``.
    """
    base = max(_MIN_GH_TIMEOUT_SEC, float(default))
    try:
        from fractalpus.autopilot import immortality as _immortality  # type: ignore[attr-defined]

        resolver = getattr(_immortality, "resolve_gh_timeout_seconds", None)
        if callable(resolver):
            resolved = float(resolver(base))
            return max(_MIN_GH_TIMEOUT_SEC, resolved)
    except Exception:
        pass

    raw_env = str(os.environ.get("FRACTALPUS_GH_TIMEOUT_SEC") or "").strip()
    if raw_env:
        try:
            return max(_MIN_GH_TIMEOUT_SEC, float(raw_env))
        except ValueError:
            pass
    return base


def write_bus_inbox(ops_dir: Path, target_cid: str, record: dict[str, Any]) -> Path:
    """Append a JSONL record to ``<ops_dir>/bus_inbox/<safe_cid>.jsonl``."""
    safe_cid = _safe_inbox_cid(target_cid)
    inbox_path = Path(ops_dir) / "bus_inbox" / f"{safe_cid}.jsonl"
    _append_jsonl(inbox_path, record)
    return inbox_path


def parse_pr_age_sec(pr: dict[str, Any], now: float) -> float:
    """Return PR age in seconds from numeric ``age_sec``, ``updatedAt``, or ``createdAt``."""
    raw_age = pr.get("age_sec")
    if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool):
        return max(0.0, float(raw_age))
    for field_name in ("updatedAt", "createdAt"):
        ep = _parse_ts_epoch(pr.get(field_name))
        if ep is not None:
            return max(0.0, float(now) - ep)
    return 0.0


def is_pr_green(pr: dict[str, Any]) -> bool:
    """Return True only when a PR is non-conflicting and all status checks pass."""
    if str(pr.get("mergeable") or "").strip().upper() == "CONFLICTING":
        return False
    if pr.get("checks_passing") is True:
        return True
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup:
        return False
    for check in rollup:
        if not isinstance(check, dict):
            return False
        conclusion = str(check.get("conclusion") or "").strip().upper()
        if conclusion:
            if conclusion not in _PASSING_CONCLUSIONS:
                return False
            continue
        state = str(check.get("state") or check.get("status") or "").strip().upper()
        if state not in _PASSING_STATES:
            return False
    return True


def is_cos_card(card: dict[str, Any]) -> bool:
    """Return True if ``card`` represents a Chief of Staff (CoS) lane."""
    role = str(card.get("role") or "").strip().lower()
    if role in {"chief_of_staff", "cos"}:
        return True

    for field_name in ("slot", "handle", "name", "title"):
        val = str(card.get(field_name) or "").strip().lower()
        if not val:
            continue
        if "chief_of_staff" in val or "@cos" in val:
            return True
        if val == "cos" or val.startswith(("cos-", "cos_")):
            return True
        if _COS_TOKEN_RE.search(val):
            return True

    tags = card.get("tags")
    if isinstance(tags, (list, tuple, set)):
        for raw_tag in tags:
            tag = str(raw_tag or "").strip().lower()
            if tag in {"cos", "chief_of_staff"} or "chief_of_staff" in tag:
                return True
    return False


def _card_is_archived(card: dict[str, Any]) -> bool:
    status = str(card.get("status") or "").strip().lower()
    return bool(card.get("archived")) or status == "archived"


def _card_is_pinned(card: dict[str, Any]) -> bool:
    if card.get("pinned") is True:
        return True
    annotations = card.get("annotations")
    if isinstance(annotations, dict) and annotations.get("pinned") is True:
        return True
    return False


def _card_is_l0(card: dict[str, Any]) -> bool:
    return str(card.get("level") or "").strip().upper() == "L0"


def _card_matches_failover_l0(card: dict[str, Any]) -> bool:
    parts = [
        str(card.get("slot") or ""),
        str(card.get("handle") or ""),
        str(card.get("name") or ""),
        str(card.get("title") or ""),
        str(card.get("role") or ""),
    ]
    tags = card.get("tags")
    if isinstance(tags, (list, tuple, set)):
        parts.extend(str(t or "") for t in tags)
    haystack = " ".join(parts).lower()
    return any(marker in haystack for marker in _FAILOVER_L0_MARKERS)


def resolve_primary_l0_cids(
    all_cards_by_cid: dict[str, dict[str, Any]],
    *,
    include_failover_l0_4: bool = False,
    extra_failover_cids: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return active, unarchived L0 CIDs (optionally prioritizing/including failover L0 #4)."""
    active_l0: list[str] = []
    failover_l0: list[str] = []

    for key, card in all_cards_by_cid.items():
        if not isinstance(card, dict):
            continue
        cid = str(card.get("cid") or card.get("conversation_id") or key or "").strip()
        if not cid:
            continue
        if _is_card_inactive(card) or _card_is_archived(card):
            continue
        if not _card_is_l0(card):
            continue
        if include_failover_l0_4 and _card_matches_failover_l0(card):
            failover_l0.append(cid)
        else:
            active_l0.append(cid)

    ordered: list[str] = []
    if include_failover_l0_4:
        ordered.extend(active_l0)
        ordered.extend(failover_l0)
        if extra_failover_cids:
            for extra in extra_failover_cids:
                cleaned = str(extra or "").strip()
                if cleaned:
                    ordered.append(cleaned)
    else:
        ordered.extend(active_l0)

    deduped: list[str] = []
    seen: set[str] = set()
    for cid in ordered:
        if cid not in seen:
            seen.add(cid)
            deduped.append(cid)
    return deduped


def build_zombie_retire_command(cid: str) -> list[str]:
    """Build the exact non-destructive archive retire CLI command for a zombie lane."""
    return [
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


def fetch_open_prs(*, timeout: float | None = None) -> list[dict[str, Any]]:
    """Fetch open PR metadata via ``gh pr list`` using the guarded timeout floor."""
    eff_timeout = resolve_gh_timeout_seconds(30.0) if timeout is None else max(
        _MIN_GH_TIMEOUT_SEC, float(timeout)
    )
    cmd = [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--json",
        "number,title,url,updatedAt,createdAt,mergeable,statusCheckRollup",
    ]
    try:
        proc = subprocess.run(
            cmd,
            **windows_silent_subprocess_kwargs(),
            capture_output=True,
            text=True,
            timeout=eff_timeout,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def _extract_idle_age_sec(card: dict[str, Any], now: float) -> float:
    """Compute idle age in seconds from explicit age hints or timestamp fields."""
    for age_field in ("idle_age_sec", "silence_age_sec"):
        raw = card.get(age_field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return max(0.0, float(raw))
    for ts_field in (
        "last_activity_epoch",
        "last_activity_at",
        "last_activity_utc",
        "updated_epoch",
        "updated_at",
        "updated_utc",
        "idle_since",
        "started_epoch",
        "started_at",
    ):
        ep = _parse_ts_epoch(card.get(ts_field))
        if ep is not None:
            return max(0.0, now - ep)
    raw_cp = card.get("_card_path")
    if raw_cp:
        cp = Path(str(raw_cp))
        try:
            if cp.is_file():
                return max(0.0, now - cp.stat().st_mtime)
        except OSError:
            pass
    return 0.0


def _card_run_state(card: dict[str, Any]) -> str:
    raw = str(card.get("run_state") or card.get("status") or "").strip().upper()
    return raw


def _is_card_idle(card: dict[str, Any], live_state: str = "") -> bool:
    if live_state:
        norm_live = live_state.strip().upper()
        if norm_live in _RUNNING_STATES:
            return False
        if norm_live in IDLE_STATE_VALUES:
            return True
    for key in ("run_state", "status"):
        val = str(card.get(key) or "").strip().upper()
        if val in _RUNNING_STATES:
            return False
        if val in IDLE_STATE_VALUES:
            return True
    return False


_MONOTONIC_PROGRESS_FIELDS: tuple[str, ...] = (
    "step_count",
    "progress_count",
    "progress_counter",
    "stream_seq",
    "output_bytes",
    "tokens_generated",
    "events_count",
    "tool_calls_count",
    "last_progress_epoch",
    "last_stream_epoch",
)


def _cooldown_active(last_ts: Any, now: float, cooldown_sec: float) -> bool:
    """Return True when a cooldown timestamp is active, without freezing on backward clock skew."""
    try:
        last_f = float(last_ts or 0.0)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(last_f) or last_f <= 0.0:
        return False
    if now < last_f:
        return False
    return (now - last_f) < cooldown_sec


def _extract_monotonic_progress_snapshot(card: dict[str, Any]) -> dict[str, float]:
    """Extract numeric monotonic progress signals from a lane card."""
    snapshot: dict[str, float] = {}
    for field_name in _MONOTONIC_PROGRESS_FIELDS:
        raw = card.get(field_name)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            snapshot[field_name] = float(raw)
    return snapshot


def _has_completed_done_json(card: dict[str, Any]) -> bool:
    """Return True if a completed DONE.json sentinel exists for this card or worktree."""
    if _latest_done_sentinel_ts(card) > 0.0:
        return True
    candidate_paths: list[Path] = []
    explicit_path = card.get("done_json_path")
    if explicit_path:
        candidate_paths.append(Path(str(explicit_path)))
    worktree = card_worktree(card)
    if worktree:
        wt_path = Path(str(worktree))
        candidate_paths.append(wt_path / "DONE.json")
        candidate_paths.append(wt_path / ".ops" / "DONE.json")
    for path in candidate_paths:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return True
        except (OSError, json.JSONDecodeError):
            continue
    return False


def _is_card_completed_unarchived(card: dict[str, Any]) -> bool:
    if _card_is_archived(card):
        return False
    if _latest_done_sentinel_ts(card) > 0.0:
        return True
    if bool(card.get("done")) or bool(card.get("completed")):
        return True
    status = str(card.get("status") or "").strip().lower()
    return status in {"done", "completed", "retired"}


class StuckSwarmDetector:
    """Detect stalled conversations, CoS failover triggers, and completed unarchived zombies."""

    def __init__(
        self,
        repo_root: Path | str | None = None,
        shifts_dir: Path | str | None = None,
        state_path: Path | str | None = None,
        clock: Callable[[], float] | None = None,
        bus_sender: Callable[..., Any] | None = None,
        pr_backlog_checker: Callable[[], list[dict[str, Any]]] | None = None,
        retire_runner: Callable[[list[str]], Any] | None = None,
        l0_target_resolver: Callable[[dict[str, dict[str, Any]]], list[str]] | None = None,
        active_process_checker: Callable[[str | Path | None], bool] | None = None,
        live_state_checker: Callable[[str], str] | None = None,
        merged_pr_checker: Callable[[dict[str, Any]], bool] | None = None,
        failover_l0_cids: list[str] | tuple[str, ...] | None = None,
        nudge_threshold_sec: float = 120.0,
        escalate_threshold_sec: float = 240.0,
        nudge_cooldown_sec: float = 120.0,
        escalate_cooldown_sec: float = 240.0,
        cos_wedge_threshold_sec: float = 180.0,
        cos_alert_cooldown_sec: float = 300.0,
        green_pr_backlog_count: int = 3,
        green_pr_backlog_age_sec: float = 300.0,
        zombie_archive_age_sec: float = 300.0,
        dry_run: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve() if repo_root else Path.cwd().resolve()
        self.shifts_dir = (
            Path(shifts_dir).expanduser().resolve()
            if shifts_dir is not None
            else resolve_default_shifts_dir(self.repo_root)
        )
        self.ops_dir = self.repo_root / ".ops"
        self.state_path = (
            Path(state_path).expanduser().resolve()
            if state_path is not None
            else self.ops_dir / "autopilot" / "stuck_swarm_detector_state.json"
        )
        self.clock = clock or time.time
        self.bus_sender = bus_sender
        self.pr_backlog_checker = pr_backlog_checker
        self.retire_runner = retire_runner
        self.l0_target_resolver = l0_target_resolver
        self.active_process_checker = active_process_checker
        self.live_state_checker = live_state_checker
        self.merged_pr_checker = merged_pr_checker
        self.failover_l0_cids = tuple(str(c).strip() for c in (failover_l0_cids or ()) if str(c).strip())
        self.nudge_threshold_sec = float(nudge_threshold_sec)
        self.escalate_threshold_sec = float(escalate_threshold_sec)
        self.nudge_cooldown_sec = float(nudge_cooldown_sec)
        self.escalate_cooldown_sec = float(escalate_cooldown_sec)
        self.cos_wedge_threshold_sec = float(cos_wedge_threshold_sec)
        self.cos_alert_cooldown_sec = float(cos_alert_cooldown_sec)
        self.green_pr_backlog_count = int(green_pr_backlog_count)
        self.green_pr_backlog_age_sec = float(green_pr_backlog_age_sec)
        self.zombie_archive_age_sec = float(zombie_archive_age_sec)
        self.dry_run = bool(dry_run)

    def _load_cards(self) -> dict[str, dict[str, Any]]:
        cards: dict[str, dict[str, Any]] = {}
        if not self.shifts_dir.is_dir():
            return cards
        for path in sorted(self.shifts_dir.glob("*.json")):
            data = _read_json(path, None)
            if not isinstance(data, dict):
                continue
            cid = str(data.get("cid") or data.get("conversation_id") or path.stem).strip()
            if not cid:
                continue
            entry = dict(data)
            entry.setdefault("cid", cid)
            entry.setdefault("_card_path", str(path))
            cards[cid] = entry
        return cards

    def _load_state(self) -> dict[str, Any]:
        raw = _read_json(self.state_path, {})
        if not isinstance(raw, dict):
            raw = {}
        raw.setdefault("lanes", {})
        raw.setdefault("cos_alerts", {})
        raw.setdefault("archived_zombies", {})
        if not isinstance(raw["lanes"], dict):
            raw["lanes"] = {}
        if not isinstance(raw["cos_alerts"], dict):
            raw["cos_alerts"] = {}
        if not isinstance(raw["archived_zombies"], dict):
            raw["archived_zombies"] = {}
        return raw

    def _save_state(self, state: dict[str, Any]) -> None:
        if self.dry_run:
            return
        _write_json_atomic(self.state_path, state)

    def _check_live_state(self, cid: str) -> str:
        if self.live_state_checker is None:
            return ""
        try:
            return str(self.live_state_checker(cid) or "").strip().upper()
        except Exception:
            return ""

    def _has_active_process(self, worktree: str | Path | None) -> bool:
        if self.active_process_checker is None:
            return False
        try:
            return bool(self.active_process_checker(worktree))
        except Exception:
            return False

    def _has_merged_pr(self, card: dict[str, Any]) -> bool:
        if card.get("pr_merged") is True or card.get("merged") is True:
            return True
        if str(card.get("pr_state") or "").strip().upper() == "MERGED":
            return True
        if card.get("merged_at"):
            return True
        if self.merged_pr_checker is None:
            return False
        try:
            return bool(self.merged_pr_checker(card))
        except Exception:  # noqa: BLE001
            return False

    def _deliver_bus_message(
        self,
        target_cid: str,
        kind: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        receipt: dict[str, Any] = {"target_cid": target_cid, "kind": kind}
        if self.dry_run:
            receipt["skipped"] = "dry_run"
            return receipt

        inbox_record = {
            "ts": _utc_iso(self.clock()),
            "source": "stuck_swarm_detector",
            "kind": kind,
            "target_cid": target_cid,
            "payload": payload,
        }
        inbox_path = write_bus_inbox(self.ops_dir, target_cid, inbox_record)
        receipt["inbox_path"] = str(inbox_path)

        if self.bus_sender is not None:
            try:
                self.bus_sender(target_cid, kind, payload)
                receipt["sent"] = True
            except TypeError:
                self.bus_sender(target_cid, json.dumps(payload, sort_keys=True))
                receipt["sent"] = True
            except Exception as exc:
                receipt["sent"] = False
                receipt["error"] = str(exc)
            return receipt

        cmd = [
            "fractalpus",
            "bus",
            "send",
            "--to",
            target_cid,
            "--message",
            json.dumps({"kind": kind, **payload}, sort_keys=True),
        ]
        try:
            proc = subprocess.run(
                resolve_windowless_fractalpus_cli_cmd(cmd),
                **windows_silent_subprocess_kwargs(),
                capture_output=True,
                text=True,
                timeout=resolve_gh_timeout_seconds(30.0),
                check=False,
            )
            receipt["sent"] = proc.returncode == 0
            receipt["returncode"] = proc.returncode
        except Exception as exc:
            receipt["sent"] = False
            receipt["error"] = str(exc)
        return receipt

    def _resolve_l0_targets(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        *,
        include_failover_l0_4: bool,
    ) -> list[str]:
        if self.l0_target_resolver is not None:
            resolved = [
                str(c).strip()
                for c in (self.l0_target_resolver(all_cards_by_cid) or [])
                if str(c).strip()
            ]
            if include_failover_l0_4 and self.failover_l0_cids:
                for extra in self.failover_l0_cids:
                    if extra not in resolved:
                        resolved.append(extra)
            return list(dict.fromkeys(resolved))
        return resolve_primary_l0_cids(
            all_cards_by_cid,
            include_failover_l0_4=include_failover_l0_4,
            extra_failover_cids=self.failover_l0_cids,
        )

    def _has_monotonic_progress(
        self,
        card: dict[str, Any],
        lane_state: dict[str, Any],
        now: float,
    ) -> bool:
        """Return True if the lane shows real monotonic progress within the nudge window."""
        current = _extract_monotonic_progress_snapshot(card)
        if not current:
            return False

        prev_raw = lane_state.get("last_progress_snapshot")
        prev: dict[str, float] = (
            {str(k): float(v) for k, v in prev_raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            if isinstance(prev_raw, dict)
            else {}
        )
        advanced = any(
            (key not in prev and val > 0.0) or (key in prev and val > prev[key])
            for key, val in current.items()
        )
        if advanced:
            lane_state["last_progress_snapshot"] = current
            lane_state["last_progress_at"] = now
            lane_state["nudge_count"] = 0
            lane_state.pop("last_nudged_at", None)
            lane_state.pop("last_escalated_at", None)
            return True

        try:
            last_progress_at = float(lane_state.get("last_progress_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(last_progress_at) or last_progress_at <= 0.0:
            return False
        if now < last_progress_at:
            lane_state["last_progress_at"] = now
            return True
        return (now - last_progress_at) <= self.nudge_threshold_sec

    def _sweep_stalled_lanes(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        state: dict[str, Any],
        now: float,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        lanes_state: dict[str, Any] = state["lanes"]
        primary_l0s = self._resolve_l0_targets(all_cards_by_cid, include_failover_l0_4=False)

        for key, card in all_cards_by_cid.items():
            if not isinstance(card, dict):
                continue
            cid = str(card.get("cid") or card.get("conversation_id") or key or "").strip()
            if not cid:
                continue
            if _is_card_inactive(card) or _card_is_archived(card):
                continue
            if _has_completed_done_json(card) or self._has_merged_pr(card):
                continue

            live_state = self._check_live_state(cid)
            if not _is_card_idle(card, live_state):
                continue

            worktree = card_worktree(card)
            if self._has_active_process(worktree):
                continue

            lane_state = lanes_state.setdefault(cid, {})
            if not isinstance(lane_state, dict):
                lane_state = {}
                lanes_state[cid] = lane_state

            if self._has_monotonic_progress(card, lane_state, now):
                continue

            idle_age = _extract_idle_age_sec(card, now)
            if idle_age <= self.nudge_threshold_sec:
                continue

            nudge_count = int(lane_state.get("nudge_count", 0))
            payload: dict[str, Any] = {
                "cid": cid,
                "slot": str(card.get("slot") or ""),
                "level": str(card.get("level") or ""),
                "role": str(card.get("role") or ""),
                "idle_age_sec": round(idle_age, 1),
                "run_state": live_state or _card_run_state(card),
                "worktree": str(worktree or ""),
                "issue": card_issue(card),
                "nudge_count": nudge_count,
            }

            if idle_age > self.escalate_threshold_sec:
                if _cooldown_active(lane_state.get("last_escalated_at"), now, self.escalate_cooldown_sec):
                    continue
                parent_cid = str(
                    card.get("parent_cid") or card.get("parent_conversation_id") or ""
                ).strip()
                targets: list[str] = []
                if parent_cid and parent_cid != cid:
                    targets.append(parent_cid)
                for l0_cid in primary_l0s:
                    if l0_cid != cid and l0_cid not in targets:
                        targets.append(l0_cid)
                deliveries = [
                    self._deliver_bus_message(t, "stuck_swarm_escalate", payload)
                    for t in targets
                ]
                lane_state["last_escalated_at"] = now
                lane_state["escalate_count"] = int(lane_state.get("escalate_count", 0)) + 1
                events.append(
                    {
                        "action": "stuck_swarm_escalate",
                        "cid": cid,
                        "targets": targets,
                        "deliveries": deliveries,
                        "payload": payload,
                        "dry_run": self.dry_run,
                    }
                )
                continue

            if _cooldown_active(lane_state.get("last_nudged_at"), now, self.nudge_cooldown_sec):
                continue
            nudge_count += 1
            payload["nudge_count"] = nudge_count
            delivery = self._deliver_bus_message(cid, "stuck_swarm_nudge", payload)
            lane_state["last_nudged_at"] = now
            lane_state["nudge_count"] = nudge_count
            events.append(
                {
                    "action": "stuck_swarm_nudge",
                    "cid": cid,
                    "targets": [cid],
                    "deliveries": [delivery],
                    "payload": payload,
                    "dry_run": self.dry_run,
                }
            )
        return events

    def _emit_cos_failover_alert(
        self,
        *,
        trigger_key: str,
        reason: str,
        targets: list[str],
        payload: dict[str, Any],
        state: dict[str, Any],
        now: float,
    ) -> dict[str, Any] | None:
        cos_alerts: dict[str, Any] = state["cos_alerts"]
        if _cooldown_active(cos_alerts.get(trigger_key), now, self.cos_alert_cooldown_sec):
            return None

        full_payload = {
            "tag": "[COS_FAILOVER_ALERT]",
            "reason": reason,
            **payload,
        }
        deliveries = [
            self._deliver_bus_message(target, "cos_failover_alert", full_payload)
            for target in targets
        ]
        cos_alerts[trigger_key] = now
        return {
            "action": "cos_failover_alert",
            "tag": "[COS_FAILOVER_ALERT]",
            "reason": reason,
            "trigger_key": trigger_key,
            "targets": targets,
            "deliveries": deliveries,
            "payload": full_payload,
            "dry_run": self.dry_run,
        }

    def _sweep_cos_failover(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        state: dict[str, Any],
        now: float,
        *,
        check_prs: bool,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        failover_targets = self._resolve_l0_targets(
            all_cards_by_cid,
            include_failover_l0_4=True,
        )

        if check_prs:
            checker = self.pr_backlog_checker or fetch_open_prs
            try:
                open_prs = checker() or []
            except Exception:
                open_prs = []
            stale_green: list[dict[str, Any]] = []
            for pr in open_prs:
                if not isinstance(pr, dict):
                    continue
                if not is_pr_green(pr):
                    continue
                age_sec = parse_pr_age_sec(pr, now)
                if age_sec > self.green_pr_backlog_age_sec:
                    stale_green.append(
                        {
                            "number": pr.get("number"),
                            "title": pr.get("title"),
                            "url": pr.get("url"),
                            "age_sec": round(age_sec, 1),
                        }
                    )
            if len(stale_green) >= self.green_pr_backlog_count:
                evt = self._emit_cos_failover_alert(
                    trigger_key="green_pr_backlog",
                    reason="green_pr_backlog",
                    targets=failover_targets,
                    payload={
                        "green_pr_count": len(stale_green),
                        "threshold_count": self.green_pr_backlog_count,
                        "threshold_age_sec": self.green_pr_backlog_age_sec,
                        "prs": stale_green,
                    },
                    state=state,
                    now=now,
                )
                if evt is not None:
                    events.append(evt)

        for key, card in all_cards_by_cid.items():
            if not isinstance(card, dict):
                continue
            cid = str(card.get("cid") or card.get("conversation_id") or key or "").strip()
            if not cid or not is_cos_card(card):
                continue
            if _is_card_inactive(card) or _card_is_archived(card):
                continue
            if _has_completed_done_json(card) or self._has_merged_pr(card):
                continue

            live_state = self._check_live_state(cid)
            if not _is_card_idle(card, live_state):
                continue
            worktree = card_worktree(card)
            if self._has_active_process(worktree):
                continue

            lane_state = state["lanes"].setdefault(cid, {})
            if not isinstance(lane_state, dict):
                lane_state = {}
                state["lanes"][cid] = lane_state
            if self._has_monotonic_progress(card, lane_state, now):
                continue

            idle_age = _extract_idle_age_sec(card, now)
            if idle_age <= self.cos_wedge_threshold_sec:
                continue

            targets = [t for t in failover_targets if t != cid] or list(failover_targets)
            evt = self._emit_cos_failover_alert(
                trigger_key=f"wedged_cos:{cid}",
                reason="wedged_cos",
                targets=targets,
                payload={
                    "cid": cid,
                    "slot": str(card.get("slot") or ""),
                    "level": str(card.get("level") or ""),
                    "role": str(card.get("role") or ""),
                    "idle_age_sec": round(idle_age, 1),
                    "run_state": live_state or _card_run_state(card),
                    "worktree": str(worktree or ""),
                },
                state=state,
                now=now,
            )
            if evt is not None:
                events.append(evt)
        return events

    def _sweep_zombies(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        state: dict[str, Any],
        now: float,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        archived_state: dict[str, Any] = state["archived_zombies"]

        for key, card in all_cards_by_cid.items():
            if not isinstance(card, dict):
                continue
            cid = str(card.get("cid") or card.get("conversation_id") or key or "").strip()
            if not cid:
                continue
            if cid in archived_state:
                continue
            if not _is_card_completed_unarchived(card):
                continue
            # Hard safety guards: never retire pinned cards or L0/L1 lanes.
            if _card_is_pinned(card):
                continue
            level = str(card.get("level") or "").strip().upper()
            if level in {"L0", "L1"}:
                continue

            done_ts = _extract_card_done_ts(card, now)
            if done_ts <= 0.0:
                continue
            done_age = max(0.0, now - done_ts)
            if done_age <= self.zombie_archive_age_sec:
                continue

            cmd = build_zombie_retire_command(cid)
            retire_rc: int | None = None
            retire_error: str | None = None
            if not self.dry_run:
                try:
                    if self.retire_runner is not None:
                        res = self.retire_runner(cmd)
                        retire_rc = int(getattr(res, "returncode", 0)) if res is not None else 0
                    else:
                        proc = subprocess.run(
                            resolve_windowless_fractalpus_cli_cmd(cmd),
                            **windows_silent_subprocess_kwargs(),
                            capture_output=True,
                            text=True,
                            timeout=resolve_gh_timeout_seconds(30.0),
                            check=False,
                        )
                        retire_rc = proc.returncode
                except Exception as exc:
                    retire_rc = 1
                    retire_error = str(exc)
                if retire_rc == 0:
                    archived_state[cid] = now

            event: dict[str, Any] = {
                "action": "archive_zombie_sweep",
                "tag": "[ARCHIVE_ZOMBIE_SWEEP]",
                "cid": cid,
                "level": level,
                "done_age_sec": round(done_age, 1),
                "command": cmd,
                "returncode": retire_rc,
                "dry_run": self.dry_run,
            }
            if retire_error is not None:
                event["error"] = retire_error
            events.append(event)
        return events

    def sweep(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]] | None = None,
        *,
        check_prs: bool = True,
    ) -> list[dict[str, Any]]:
        """Run one complete stuck-swarm, CoS failover, and zombie archive sweep."""
        now = float(self.clock())
        cards = all_cards_by_cid if all_cards_by_cid is not None else self._load_cards()
        state = self._load_state()

        events: list[dict[str, Any]] = []
        try:
            self.last_boot_stall_report = scan_boot_stalls(
                cards.values(),
                stall_threshold_sec=self.nudge_threshold_sec,
                restart_threshold_sec=self.escalate_threshold_sec,
                now=now,
            )
        except Exception:  # noqa: BLE001
            self.last_boot_stall_report = None
        events.extend(self._sweep_stalled_lanes(cards, state, now))
        events.extend(self._sweep_cos_failover(cards, state, now, check_prs=check_prs))
        events.extend(self._sweep_zombies(cards, state, now))

        self._save_state(state)
        return events


__all__ = [
    "StuckSwarmDetector",
    "build_zombie_retire_command",
    "fetch_open_prs",
    "is_cos_card",
    "is_pr_green",
    "parse_pr_age_sec",
    "resolve_gh_timeout_seconds",
    "resolve_primary_l0_cids",
    "write_bus_inbox",
]
