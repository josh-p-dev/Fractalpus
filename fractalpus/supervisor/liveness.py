"""Supervisor cell: liveness."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from typing import Callable
import collections
import json
import math
import os
import pathlib
import re
import time

from fractalpus.supervisor.common import (
    DEFAULT_SWARM_IDLE_GRACE,
    OrgPhysicsContract,
    TERMINAL_SHIFT_STATUSES,
    _default_brain_roots,
    _emit_supervisor_decision_effect,
    _import_config_loader,
    _is_finite_num,
    _load_shift_cards_map,
    _parse_iso_utc_ts,
    _read_json_dict_quiet,
    _resolve_path_against,
    _safe_cid,
    classify_terminal_status,
    is_retired_entry,
    is_waiting_parent_entry,
)
from fractalpus.supervisor.zombie_watchdog_telemetry import (
    build_liveness_watchdog_snapshot,
    classify_heartbeat,
    classify_lease_expiry,
    emit_watchdog_telemetry,
    extract_heartbeat_value,
    extract_lease_expiry_value,
)

_BG_TASK_START_RE = re.compile(
    r'background\s+task\s+with\s+task\s+id:\s*(?:\\"|["\'`])?([A-Za-z0-9._:/-]+)',
    re.IGNORECASE,
)


_BG_TASK_FINISH_RE = re.compile(
    r'Task\s+id\s*(?:\\"|["\'`])?([A-Za-z0-9._:/-]+)(?:\\"|["\'`])?\s+'
    r'(?:finished|completed|failed|cancelled|canceled|killed|terminated|exited|stopped)',
    re.IGNORECASE,
)


def _clean_task_id(raw_tid: Any) -> str:
    return str(raw_tid or "").strip().strip("\"'").rstrip(".,;").strip("\"'")


def _extract_bg_record_texts(rec: Mapping[str, Any] | None, raw_line: str) -> list[str]:
    texts: list[str] = []
    if isinstance(rec, Mapping):
        content = rec.get("content")
        if isinstance(content, str) and content:
            texts.append(content)
        elif content is not None:
            try:
                texts.append(json.dumps(content, ensure_ascii=True))
            except (TypeError, ValueError):
                texts.append(str(content))
    if not texts and raw_line:
        texts.append(raw_line)
    elif raw_line and not isinstance(rec, Mapping):
        texts.append(raw_line)
    return texts


def _extract_killed_task_ids(obj: Any) -> list[str]:
    found: list[str] = []
    if not isinstance(obj, dict):
        return found
    for container_key in ("tool_calls", "calls", "events"):
        nested = obj.get(container_key)
        if isinstance(nested, list):
            for item in nested:
                found.extend(_extract_killed_task_ids(item))
    tool = ""
    for key in ("tool", "tool_name", "toolName", "name", "function"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            tool = val.strip().lower()
            break
    if tool == "manage_task":
        sources: list[dict[str, Any]] = [obj]
        for ak in ("args", "arguments", "input"):
            av = obj.get(ak)
            if isinstance(av, dict):
                sources.append(av)
            elif isinstance(av, str) and av.strip().startswith("{"):
                try:
                    parsed = json.loads(av)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    sources.append(parsed)
        action = ""
        tid = ""
        for src in sources:
            if not action:
                av = src.get("Action") if src.get("Action") is not None else src.get("action")
                if av is not None:
                    action = str(av).strip().strip("\"'").lower()
            if not tid:
                tv = src.get("TaskId") if src.get("TaskId") is not None else src.get("task_id")
                if tv is not None:
                    tid = _clean_task_id(tv)
        if action == "kill" and tid:
            found.append(tid)
    return found


def detect_active_background_tasks(
    cid: str,
    *,
    brain_roots: list[pathlib.Path] | None = None,
    active_window_s: float = DEFAULT_SWARM_IDLE_GRACE,
    max_task_age_s: float = 3600.0,
    entry: dict[str, Any] | None = None,
    now_s: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Detect active background tasks via tasks dir mtimes, unresolved transcript IDs, and tail RUNNING steps."""
    if not str(cid or "").strip():
        return False, {}
    safe_cid = _safe_cid(cid)
    if not safe_cid:
        return False, {}

    roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
    if now_s is not None:
        if not _is_finite_num(now_s) or float(now_s) < 0:
            return False, {"reason": "invalid_now_s"}
        ref_now = float(now_s)
    else:
        ref_now = time.time()
    if (
        not _is_finite_num(active_window_s)
        or float(active_window_s) < 0
        or not _is_finite_num(max_task_age_s)
        or float(max_task_age_s) < 0
    ):
        return False, {"reason": "invalid_time_window"}
    effective_max_age = max(float(max_task_age_s), float(active_window_s), 60.0)

    tasks_dirs: list[pathlib.Path] = []
    seen_task_dirs: set[str] = set()
    tx_paths: list[pathlib.Path] = []
    seen_tx_paths: set[str] = set()

    def _add_tasks_dir(p: pathlib.Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen_task_dirs:
            return
        seen_task_dirs.add(key)
        if p.is_dir():
            tasks_dirs.append(p)

    def _add_tx_path(p: pathlib.Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen_tx_paths:
            return
        seen_tx_paths.add(key)
        if p.is_file():
            tx_paths.append(p)

    for root in roots:
        _add_tasks_dir(root / "brain" / safe_cid / ".system_generated" / "tasks")
        _add_tasks_dir(root / safe_cid / ".system_generated" / "tasks")
        _add_tx_path(root / "brain" / safe_cid / ".system_generated" / "logs" / "transcript.jsonl")
        _add_tx_path(root / safe_cid / ".system_generated" / "logs" / "transcript.jsonl")

    for extra_tx in find_child_transcript_paths(cid, entry=entry, brain_roots=brain_roots):
        if extra_tx.suffix.lower() == ".jsonl":
            _add_tx_path(extra_tx)

    # Collect task log files upfront so Signal B can fall back to task log mtimes.
    task_files: list[tuple[pathlib.Path, float]] = []
    task_file_mtimes_by_key: dict[str, float] = {}
    for tdir in tasks_dirs:
        try:
            dir_entries = list(tdir.iterdir())
        except OSError:
            continue
        for f in dir_entries:
            try:
                if not f.is_file():
                    continue
                mtime = float(f.stat().st_mtime)
                if not math.isfinite(mtime) or mtime < 0:
                    continue
            except OSError:
                continue
            task_files.append((f, mtime))
            prev_stem = task_file_mtimes_by_key.get(f.stem)
            if prev_stem is None or mtime > prev_stem:
                task_file_mtimes_by_key[f.stem] = mtime
            prev_name = task_file_mtimes_by_key.get(f.name)
            if prev_name is None or mtime > prev_name:
                task_file_mtimes_by_key[f.name] = mtime

    # Pass 1: parse transcript tails chronologically for active/finished task IDs and last non-hook steps.
    active_tasks: dict[str, dict[str, Any]] = {}
    finished_task_ids: set[str] = set()
    last_non_hook_entries: list[tuple[dict[str, Any], float]] = []

    def _mark_task_started(tid: str, *, created_ts: float | None, tx_mtime: float) -> None:
        active_tasks[tid] = {
            "created_ts": created_ts,
            "tx_mtime": tx_mtime,
        }
        finished_task_ids.discard(tid)

    def _mark_task_finished(tid: str) -> None:
        active_tasks.pop(tid, None)
        finished_task_ids.add(tid)
        if "/" not in tid:
            for k in list(active_tasks):
                if k.rsplit("/", 1)[-1] == tid:
                    active_tasks.pop(k, None)

    for tx_path in tx_paths:
        try:
            tx_mtime = float(tx_path.stat().st_mtime)
            if not math.isfinite(tx_mtime) or tx_mtime < 0:
                continue
        except OSError:
            continue
        text = _read_tail_text(tx_path, tail_bytes=524288)
        if not text:
            continue
        last_non_hook: dict[str, Any] | None = None
        for raw_line in text.splitlines():
            stripped = raw_line.strip().lstrip("\ufeff")
            if not stripped:
                continue
            rec: dict[str, Any] | None = None
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        rec = parsed
                except ValueError:
                    rec = None

            texts = _extract_bg_record_texts(rec, stripped)
            rec_created_at = rec.get("created_at") if isinstance(rec, dict) else None
            rec_ts = _parse_iso_utc_ts(rec_created_at) if rec_created_at is not None else None
            rec_status = str(rec.get("status") or "").strip().upper() if isinstance(rec, dict) else ""

            for txt in texts:
                for m in _BG_TASK_START_RE.finditer(txt):
                    tid = _clean_task_id(m.group(1))
                    if tid:
                        _mark_task_started(tid, created_ts=rec_ts, tx_mtime=tx_mtime)
            if isinstance(rec, dict) and rec_status in {"RUNNING", "IN_PROGRESS"}:
                for fk in ("task_id", "background_task_id"):
                    fv = _clean_task_id(rec.get(fk))
                    if fv:
                        _mark_task_started(fv, created_ts=rec_ts, tx_mtime=tx_mtime)

            for txt in texts:
                for m in _BG_TASK_FINISH_RE.finditer(txt):
                    tid = _clean_task_id(m.group(1))
                    if tid:
                        _mark_task_finished(tid)

            if isinstance(rec, dict):
                for ktid in _extract_killed_task_ids(rec):
                    _mark_task_finished(ktid)

                type_up = str(rec.get("type") or "").strip().upper()
                if type_up != "SYSTEM_MESSAGE":
                    last_non_hook = rec

        if last_non_hook is not None:
            last_non_hook_entries.append((last_non_hook, tx_mtime))

    active_short_ids = {k.rsplit("/", 1)[-1] for k in active_tasks}
    finished_short_ids = {k.rsplit("/", 1)[-1] for k in finished_task_ids}
    bare_finished_ids = {k for k in finished_task_ids if "/" not in k}

    # Signal B: unresolved background task IDs within effective_max_age.
    unresolved_tasks: list[str] = []
    watchdog_tasks: list[dict[str, Any]] = []
    for tid, meta in active_tasks.items():
        short_tid = tid.rsplit("/", 1)[-1]
        start_ts = meta.get("created_ts")
        if start_ts is None:
            start_ts = task_file_mtimes_by_key.get(short_tid)
        if start_ts is None:
            start_ts = task_file_mtimes_by_key.get(f"{short_tid}.log")
        if start_ts is None:
            start_ts = meta.get("tx_mtime")
        watchdog_tasks.append({
            "task_id": tid,
            "started_at": start_ts,
            "finished": False,
        })
        if _is_finite_num(start_ts) and float(start_ts) >= 0 and (ref_now - float(start_ts)) <= effective_max_age:
            unresolved_tasks.append(tid)

    # Signal C: last non-hook step in transcript is RUNNING / IN_PROGRESS.
    running_tail_step: dict[str, Any] | None = None
    for last_rec, tx_mtime in last_non_hook_entries:
        st_up = str(last_rec.get("status") or "").strip().upper()
        if st_up not in {"RUNNING", "IN_PROGRESS"}:
            continue
        step_tids: list[str] = []
        for fk in ("task_id", "background_task_id"):
            fv = _clean_task_id(last_rec.get(fk))
            if fv:
                step_tids.append(fv)
        for txt in _extract_bg_record_texts(last_rec, ""):
            for m in _BG_TASK_START_RE.finditer(txt):
                mtid = _clean_task_id(m.group(1))
                if mtid:
                    step_tids.append(mtid)
        if any(
            t in finished_task_ids
            or ("/" not in t and t in finished_short_ids and t not in active_short_ids)
            or (t not in active_tasks and t.rsplit("/", 1)[-1] in bare_finished_ids)
            for t in step_tids
        ):
            continue
        rec_ts = _parse_iso_utc_ts(last_rec.get("created_at"))
        step_ts = rec_ts if rec_ts is not None else tx_mtime
        if _is_finite_num(step_ts) and float(step_ts) >= 0 and (ref_now - float(step_ts)) <= effective_max_age:
            running_tail_step = {
                "status": st_up,
                "type": str(last_rec.get("type") or ""),
                "created_at": str(last_rec.get("created_at") or ""),
            }
            break

    # Signal A: recently modified non-finished files in .system_generated/tasks/.
    recent_task_files: list[str] = []
    best_age: float | None = None
    for f, mtime in task_files:
        if (f.stem in finished_short_ids or f.name in finished_short_ids) and (
            f.stem not in active_short_ids
        ):
            continue
        age_s = max(0.0, ref_now - mtime)
        if age_s <= active_window_s:
            recent_task_files.append(f.name)
            if best_age is None or age_s < best_age:
                best_age = age_s

    watchdog_snapshot = build_liveness_watchdog_snapshot(
        cid,
        tasks=watchdog_tasks,
        lease=entry,
        lease_expires_at=extract_lease_expiry_value(entry),
        heartbeat_at=extract_heartbeat_value(entry),
        now_s=ref_now,
        max_task_age_s=effective_max_age,
        stale_after_s=float(active_window_s),
        crash_rescue_after_s=max(float(active_window_s) * 2.0, float(active_window_s)),
    )
    emit_watchdog_telemetry(
        watchdog_snapshot,
        action="detect_active_background_tasks",
        receipt_id=f"bg_watchdog:{safe_cid}",
    )

    if recent_task_files or unresolved_tasks or running_tail_step is not None:
        signals: list[str] = []
        if recent_task_files:
            signals.append("tasks_dir_mtime")
        if unresolved_tasks:
            signals.append("transcript_unresolved_task")
        if running_tail_step is not None:
            signals.append("transcript_running_step")
        return True, {
            "reason": "active_background_task",
            "signals": signals,
            "active_task_files": sorted(set(recent_task_files)),
            "unresolved_task_ids": sorted(set(unresolved_tasks)),
            "running_step": running_tail_step,
            "latest_mtime_age_s": round(best_age, 2) if best_age is not None else None,
            "watchdog_telemetry": watchdog_snapshot,
        }
    if watchdog_snapshot.get("has_anomalies"):
        return False, {"watchdog_telemetry": watchdog_snapshot}
    return False, {}


def _has_recent_brain_or_swarm_activity(
    cid: str,
    *,
    grace_seconds: float = DEFAULT_SWARM_IDLE_GRACE,
    brain_roots: list[pathlib.Path] | None = None,
) -> bool:
    """Detect active `/swarm` workers, subagents, or background tasks under `brain/<cid>`."""
    if not cid or not _is_finite_num(grace_seconds) or float(grace_seconds) < 0:
        return False
    bg_active, _ = detect_active_background_tasks(
        cid,
        brain_roots=brain_roots,
        active_window_s=grace_seconds,
    )
    if bg_active:
        return True
    safe_cid = _safe_cid(cid)
    roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
    now = time.time()
    for root in roots:
        brain_dir = root / "brain" / safe_cid / ".system_generated"
        swarm_dir = brain_dir / "swarm"
        subagents_dir = brain_dir / "subagents"
        if not swarm_dir.is_dir() and not subagents_dir.is_dir():
            continue
        newest = 0.0
        for sub in (swarm_dir, subagents_dir):
            if not sub.is_dir():
                continue
            try:
                sub_mtime = float(sub.stat().st_mtime)
                if math.isfinite(sub_mtime) and sub_mtime >= 0:
                    newest = max(newest, sub_mtime)
                for child in sub.iterdir():
                    try:
                        child_mtime = float(child.stat().st_mtime)
                        if math.isfinite(child_mtime) and child_mtime >= 0:
                            newest = max(newest, child_mtime)
                    except OSError:
                        pass
            except OSError:
                pass
        if newest > 0 and (now - newest) <= grace_seconds:
            return True
    return False


def _default_check_done_minimal(dp: pathlib.Path, *, expected_cid: str, expected_slot: str) -> tuple[bool, str]:
    """Fallback DONE sentinel check when `org_bus._check_matching_done_sentinel` is not injected."""
    if not dp.is_file():
        return False, "missing"
    data = _read_json_dict_quiet(dp)
    if data is None:
        return False, "INVALID_DONE(invalid_json_or_non_dict)"
    file_cid = str(data.get("conversation_id") or "").strip()
    if expected_cid and file_cid and file_cid != expected_cid:
        return False, "STALE_DONE"
    file_slot = str(data.get("slot") or "").strip()
    if expected_slot and file_slot and file_slot != expected_slot:
        return False, f"INVALID_DONE(slot_mismatch:got={file_slot!r},expected={expected_slot!r})"
    classified = classify_terminal_status(data.get("status"), data)
    if not classified["is_terminal"]:
        return False, f"INVALID_DONE(invalid_done_status:{classified['terminal_status']!r})"
    if expected_cid and file_cid != expected_cid:
        return (False, "STALE_DONE") if file_cid else (False, "INVALID_DONE(missing_conversation_id)")
    return True, "DONE"


def _resolve_global_runtime_shifts_dir(ws_hint: pathlib.Path | None = None) -> pathlib.Path | None:
    """Resolve global `paths.shifts_dir` or `paths.ops_runtime_dir/shifts` via `config_loader`, if available."""
    try:
        config_loader = _import_config_loader()
        paths_cfg = config_loader.resolve_paths(ws_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return _resolve_path_against(sdir_cfg, ws_hint)
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return (_resolve_path_against(raw_ops, ws_hint) / "shifts").resolve()
    except Exception:
        pass
    return None


def _collect_candidate_shifts_dirs(
    shifts_dir: pathlib.Path | None,
    entry: dict[str, Any] | None = None,
) -> list[pathlib.Path]:
    """Collect deduplicated existing shift directories across watched, global runtime, and entry worktrees."""
    candidates: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(p: pathlib.Path | None) -> None:
        if p is None:
            return
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        key = str(rp)
        if key in seen:
            return
        seen.add(key)
        if rp.is_dir():
            candidates.append(rp)

    _add(shifts_dir)

    ws_hint: pathlib.Path | None = None
    if shifts_dir is not None:
        ws_hint = shifts_dir.parent.parent if shifts_dir.parent.name == ".ops" else shifts_dir.parent
    _add(_resolve_global_runtime_shifts_dir(ws_hint))

    if isinstance(entry, dict):
        for k in ("entry_repo_root", "repo_root", "entry_cwd", "cwd", "workspace"):
            raw = str(entry.get(k) or "").strip()
            if raw:
                _add(pathlib.Path(raw) / ".ops" / "shifts")
    return candidates


def _iter_manifest_records(payload: Any) -> list[dict[str, Any]]:
    """Extract child shift/task dicts from a manifest or registry JSON payload."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    records: list[dict[str, Any]] = []
    container_keys = ("children", "entries", "l3s", "tasks", "shifts", "workers", "items", "registry")
    has_container = False
    for k in container_keys:
        if k in payload:
            has_container = True
            val = payload[k]
            if isinstance(val, list):
                records.extend(item for item in val if isinstance(item, dict))
            elif isinstance(val, dict):
                records.extend(item for item in val.values() if isinstance(item, dict))
    if not has_container and any(k in payload for k in ("conversation_id", "cid", "status", "slot")):
        records.append(payload)
    return records


def _active_children_from_manifests(
    parent_cid: str,
    entry: dict[str, Any] | None,
    checker: Callable[..., tuple[bool, str]],
) -> list[str]:
    """Return active child conversation IDs from entry child manifests and L3 registries."""
    if not isinstance(entry, dict) or not parent_cid:
        return []
    active: list[str] = []
    seen_files: set[str] = set()
    records: list[dict[str, Any]] = []

    raw_cm = entry.get("child_manifest")
    if isinstance(raw_cm, dict):
        records.extend(_iter_manifest_records(raw_cm))
    elif isinstance(raw_cm, str) and raw_cm.strip():
        cm_path = pathlib.Path(raw_cm.strip())
        seen_files.add(str(cm_path))
        if cm_path.is_file():
            try:
                records.extend(_iter_manifest_records(json.loads(cm_path.read_text(encoding="utf-8", errors="replace"))))
            except Exception:
                pass

    search_dirs: list[pathlib.Path] = []
    for k in ("output_dir", "entry_dir"):
        raw_d = str(entry.get(k) or "").strip()
        if raw_d:
            search_dirs.append(pathlib.Path(raw_d))
    raw_ds = str(entry.get("done_sentinel") or "").strip()
    if raw_ds:
        search_dirs.append(pathlib.Path(raw_ds).parent)

    for d in search_dirs:
        if not d.is_dir():
            continue
        manifest_paths: list[pathlib.Path] = [d / "l3_registry.json", d / "child_manifest.json"]
        try:
            manifest_paths.extend(sorted(d.glob("l3*.json")))
        except OSError:
            pass
        for mp in manifest_paths:
            key = str(mp)
            if key in seen_files or not mp.is_file():
                continue
            seen_files.add(key)
            try:
                records.extend(_iter_manifest_records(json.loads(mp.read_text(encoding="utf-8", errors="replace"))))
            except Exception:
                continue

    for rec in records:
        rec_pcid = str(rec.get("parent_conversation_id") or rec.get("parent_cid") or "").strip()
        if rec_pcid and rec_pcid != parent_cid:
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES or is_retired_entry(rec):
            continue
        child_cid = str(rec.get("conversation_id") or rec.get("cid") or rec.get("id") or "").strip()
        child_slot = str(rec.get("slot") or "").strip()
        raw_dp = str(rec.get("done_sentinel") or rec.get("done_path") or "").strip()
        if raw_dp:
            dp = pathlib.Path(raw_dp)
            if dp.is_file():
                done_ok, _ = checker(dp, expected_cid=child_cid, expected_slot=child_slot)
                if done_ok:
                    continue
        if child_cid and child_cid != parent_cid and child_cid not in active:
            active.append(child_cid)
    return active


def _active_child_conversations(
    parent_cid: str,
    shifts_dir: pathlib.Path | None,
    *,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    entry: dict[str, Any] | None = None,
) -> list[str]:
    """Return active child conversation IDs whose shift card or manifest names `parent_cid` as parent."""
    pcid = str(parent_cid or "").strip()
    if not pcid:
        return []
    checker = check_done_fn or _default_check_done_minimal
    active: list[str] = []
    seen_cids: set[str] = set()

    for sdir in _collect_candidate_shifts_dirs(shifts_dir, entry=entry):
        try:
            card_paths = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in card_paths:
            card = _read_json_dict_quiet(card_path)
            if card is None:
                continue
            if str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip() != pcid:
                continue
            status = str(card.get("status") or "").strip().lower()
            if status in TERMINAL_SHIFT_STATUSES or is_retired_entry(card):
                continue
            child_cid = str(card.get("conversation_id") or card_path.stem).strip()
            child_slot = str(card.get("slot") or "").strip()
            raw_dp = str(card.get("done_sentinel") or "").strip()
            if raw_dp:
                dp = pathlib.Path(raw_dp)
                if dp.is_file():
                    done_ok, _ = checker(
                        dp,
                        expected_cid=child_cid,
                        expected_slot=child_slot,
                    )
                    if done_ok:
                        continue
            if child_cid and child_cid not in seen_cids:
                seen_cids.add(child_cid)
                active.append(child_cid)

    for m_cid in _active_children_from_manifests(pcid, entry, checker):
        if m_cid not in seen_cids:
            seen_cids.add(m_cid)
            active.append(m_cid)
    return active


def has_active_descendants(
    parent_cid: str,
    shifts_dir: pathlib.Path | None,
    *,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    active_children_fn: Callable[[str, pathlib.Path | None], list[str]] | None = None,
    max_depth: int = 3,
    entry: dict[str, Any] | None = None,
) -> list[str]:
    """Breadth-first scan for active descendant conversation IDs (cycle-safe, max depth bounded)."""
    root_cid = str(parent_cid or "").strip()
    if not root_cid:
        _emit_supervisor_decision_effect(
            module_name="liveness",
            action="has_active_descendants",
            consumer_id="supervisor.descendant_liveness_consumer",
            activation_mechanism="fractalpus.supervisor.liveness:has_active_descendants",
            effective=False,
            before="empty_cid",
            after="descendants:0",
            receipt_id="desc_liveness:empty",
        )
        return []
    if active_children_fn is None and not _collect_candidate_shifts_dirs(shifts_dir, entry=entry) and not isinstance(entry, dict):
        _emit_supervisor_decision_effect(
            module_name="liveness",
            action="has_active_descendants",
            consumer_id="supervisor.descendant_liveness_consumer",
            activation_mechanism="fractalpus.supervisor.liveness:has_active_descendants",
            effective=False,
            before=f"root:{root_cid}",
            after="skipped:no_sources",
            receipt_id=f"desc_liveness:{root_cid}",
        )
        return []
    contract_max_depth = OrgPhysicsContract().max_depth
    safe_max_depth = int(max_depth) if _is_finite_num(max_depth) else 0
    effective_max_depth = min(max(0, safe_max_depth), contract_max_depth)
    cards_by_cid: dict[str, dict[str, Any]] = {}
    if active_children_fn is None:
        for sd in _collect_candidate_shifts_dirs(shifts_dir, entry=entry):
            cards_by_cid.update(_load_shift_cards_map(sd))
    get_kids = active_children_fn or (
        lambda cid, sd: _active_child_conversations(
            cid,
            sd,
            check_done_fn=check_done_fn,
            entry=entry if cid == root_cid else cards_by_cid.get(cid),
        )
    )
    visited: set[str] = {root_cid}
    descendants: list[str] = []
    queue: collections.deque[tuple[str, int]] = collections.deque([(root_cid, 0)])
    while queue:
        cur_cid, depth = queue.popleft()
        if depth >= effective_max_depth:
            continue
        for child_cid in get_kids(cur_cid, shifts_dir):
            if child_cid in visited:
                continue
            visited.add(child_cid)
            descendants.append(child_cid)
            queue.append((child_cid, depth + 1))
    _emit_supervisor_decision_effect(
        module_name="liveness",
        action="has_active_descendants",
        consumer_id="supervisor.descendant_liveness_consumer",
        activation_mechanism="fractalpus.supervisor.liveness:has_active_descendants",
        effective=True,
        before=f"root:{root_cid},max_depth:{effective_max_depth}",
        after=f"descendants:{len(descendants)}",
        receipt_id=f"desc_liveness:{root_cid}",
    )
    return descendants


def check_child_liveness(
    cid: str | dict[str, Any],
    shifts_dir: pathlib.Path | None = None,
    *,
    grace_seconds: float = DEFAULT_SWARM_IDLE_GRACE,
    max_task_age_s: float = 3600.0,
    has_recent_activity_fn: Callable[..., bool] | None = None,
    active_children_fn: Callable[[str, pathlib.Path | None], list[str]] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    entry: dict[str, Any] | None = None,
    now_s: float | None = None,
) -> dict[str, Any]:
    """Check whether `cid` has active `/swarm`/subagent activity or live descendant conversations."""
    if isinstance(cid, dict):
        if entry is None:
            entry = cid
        cid = str(cid.get("conversation_id") or cid.get("cid") or "").strip()
    background_task_busy, background_task_info = detect_active_background_tasks(
        cid,
        brain_roots=brain_roots,
        active_window_s=grace_seconds,
        max_task_age_s=max_task_age_s,
        entry=entry,
        now_s=now_s,
    )
    if background_task_busy:
        swarm_busy = True
    elif has_recent_activity_fn is not None:
        swarm_busy = bool(has_recent_activity_fn(cid, grace_seconds=grace_seconds))
    else:
        swarm_busy = bool(
            _has_recent_brain_or_swarm_activity(
                cid, grace_seconds=grace_seconds, brain_roots=brain_roots
            )
        )
    active_descendants: list[str] = []
    children_busy = False
    if not swarm_busy:
        active_descendants = has_active_descendants(
            cid,
            shifts_dir,
            check_done_fn=check_done_fn,
            active_children_fn=active_children_fn,
            entry=entry,
        )
        children_busy = bool(active_descendants)
    card_for_cid: dict[str, Any] | None = None
    if cid and shifts_dir is not None and not is_waiting_parent_entry(entry):
        card_for_cid = _load_shift_cards_map(shifts_dir).get(cid)
    waiting_parent = is_waiting_parent_entry(entry, card_for_cid)
    bg_watchdog = background_task_info.get("watchdog_telemetry") if isinstance(background_task_info, dict) else None
    if isinstance(bg_watchdog, dict):
        watchdog_snapshot = dict(bg_watchdog)
        if card_for_cid is not None:
            lease_cls = classify_lease_expiry(
                entry if extract_lease_expiry_value(entry) is not None else card_for_cid,
                lease_expires_at=extract_lease_expiry_value(entry, card_for_cid),
                now_s=now_s,
                subject_id=str(cid or ""),
            )
            hb_cls = classify_heartbeat(
                extract_heartbeat_value(entry, card_for_cid),
                now_s=now_s,
                stale_after_s=float(grace_seconds),
                crash_rescue_after_s=max(float(grace_seconds) * 2.0, float(grace_seconds)),
                subject_id=str(cid or ""),
            )
            watchdog_snapshot["lease"] = lease_cls.to_dict()
            watchdog_snapshot["heartbeat"] = hb_cls.to_dict()
            task_anomalies = sum(
                1
                for item in watchdog_snapshot.get("task_classifications", [])
                if isinstance(item, dict) and item.get("is_anomaly")
            )
            anomaly_count = (
                task_anomalies
                + (1 if lease_cls.is_anomaly else 0)
                + (1 if hb_cls.is_anomaly else 0)
            )
            watchdog_snapshot["anomaly_count"] = anomaly_count
            watchdog_snapshot["has_anomalies"] = anomaly_count > 0
            if hb_cls.status == "crash_rescue":
                watchdog_snapshot["summary_status"] = "crash_rescue"
            elif anomaly_count > 0:
                watchdog_snapshot["summary_status"] = "degraded"
            else:
                watchdog_snapshot["summary_status"] = "healthy"
    else:
        watchdog_snapshot = build_liveness_watchdog_snapshot(
            cid,
            tasks=[],
            lease=entry if extract_lease_expiry_value(entry) is not None else card_for_cid,
            lease_expires_at=extract_lease_expiry_value(entry, card_for_cid),
            heartbeat_at=extract_heartbeat_value(entry, card_for_cid),
            now_s=now_s,
            max_task_age_s=max_task_age_s,
            stale_after_s=float(grace_seconds),
            crash_rescue_after_s=max(float(grace_seconds) * 2.0, float(grace_seconds)),
        )
    emit_watchdog_telemetry(
        watchdog_snapshot,
        action="check_child_liveness",
        receipt_id=f"liveness_watchdog:{cid or 'empty'}",
    )
    reason = (
        "active_background_task"
        if background_task_busy
        else (
            "swarm_active"
            if swarm_busy
            else (
                "children_active"
                if children_busy
                else ("waiting_parent" if waiting_parent else "idle")
            )
        )
    )
    out: dict[str, Any] = {
        "background_task_busy": background_task_busy,
        "swarm_busy": swarm_busy,
        "children_busy": children_busy,
        "waiting_parent": waiting_parent,
        "has_active_descendants": children_busy,
        "active_descendants": active_descendants,
        "active_children": active_descendants,
        "busy": swarm_busy or children_busy or waiting_parent,
        "reason": reason,
        "watchdog_telemetry": watchdog_snapshot,
    }
    if background_task_busy and background_task_info:
        out["active_background_task"] = background_task_info
    _emit_supervisor_decision_effect(
        module_name="liveness",
        action="check_child_liveness",
        consumer_id="supervisor.liveness_consumer",
        activation_mechanism="fractalpus.supervisor.liveness:check_child_liveness",
        effective=bool(cid),
        before=f"cid:{cid or 'empty'}",
        after=f"busy:{out['busy']},reason:{reason},desc:{len(active_descendants)}",
        receipt_id=f"liveness:{cid or 'empty'}",
    )
    return out


def _read_tail_text(path: pathlib.Path, tail_bytes: int = 131072, *, start_offset: int = 0) -> str:
    try:
        size = path.stat().st_size
        offset = max(0, int(start_offset))
        if offset >= size:
            return ""
        read_from = max(size - tail_bytes, offset)
        with path.open("rb") as fh:
            fh.seek(read_from)
            raw = fh.read()
        if read_from > offset:
            # Drop partial first line when seeking mid-file past `offset`.
            nl = raw.find(b"\n")
            if nl >= 0:
                raw = raw[nl + 1 :]
        text = raw.decode("utf-8", errors="replace")
        return text.lstrip("\ufeff") if read_from == 0 else text
    except OSError:
        return ""


def find_child_transcript_paths(
    cid: str,
    *,
    entry: dict[str, Any] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
) -> list[pathlib.Path]:
    """Locate transcript/sidecar files associated with a child conversation."""
    candidates: list[pathlib.Path] = []
    if isinstance(entry, dict):
        for key in ("transcript_path", "sidecar_path", "events_sidecar"):
            raw = str(entry.get(key) or "").strip()
            if raw:
                candidates.append(pathlib.Path(raw))
        out_dir = str(entry.get("output_dir") or "").strip()
        if out_dir:
            od = pathlib.Path(out_dir)
            candidates.append(od / "transcript.jsonl")
            candidates.append(od / "supervisor_sidecar.json")
            candidates.append(od / "supervisor_sidecar.jsonl")
    if cid:
        safe_cid = _safe_cid(cid)
        roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
        for root in roots:
            logs_dir = root / "brain" / safe_cid / ".system_generated" / "logs"
            candidates.append(logs_dir / "transcript.jsonl")
    seen: set[str] = set()
    found: list[pathlib.Path] = []
    for c in candidates:
        key = os.path.normcase(str(c))
        if key in seen:
            continue
        seen.add(key)
        if c.is_file():
            found.append(c)
    return found
