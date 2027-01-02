"""Supervisor cell: stall."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from typing import Callable
from typing import Sequence
import collections
import json
import os
import pathlib
import subprocess
import threading
import time

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.supervisor.common import (
    DEFAULT_LOOP_THRESHOLD,
    DEFAULT_RING_BUFFER_SIZE,
    DEFAULT_STALL_SECONDS,
    DEFAULT_SUBTREE_STALL_SECONDS,
    EVENT_BLAST_QUARANTINE,
    EVENT_RESTART_EXHAUSTED,
    EVENT_RESTART_TRIGGERED,
    EVENT_STALL_IDLE,
    EVENT_STALL_SUBTREE,
    ToolSignature,
    _default_brain_roots,
    _default_globs_may_overlap,
    _default_normalize_owned_glob,
    _emit_supervisor_decision_effect,
    _is_finite_num,
    _load_shift_cards_map,
    _path_matches_glob,
    _safe_cid,
    _utc_now_iso,
    build_supervisor_event,
    is_retired_entry,
    stable_hash,
)
from fractalpus.supervisor.liveness import (
    _collect_candidate_shifts_dirs,
    _read_tail_text,
    find_child_transcript_paths,
)
from fractalpus.supervisor.native_daemon_watchdog import (
    CrashRescueReceipt,
    ProcessInspector,
    SingletonPidLock,
    ZeroPollCrashRescueWatchdog,
    rescue_wedged_or_dead_daemon,
)
from fractalpus.supervisor.stall_forensics_engine import (
    build_stall_forensics_snapshot,
)

EVENT_STALL_RESCUE = "STALL_RESCUE"
_DONE_SENTINEL_FILENAME = "DONE.json"
_PARENT_CID_KEYS = (
    "parent_cid",
    "parent_conversation_id",
    "parentConversationId",
    "parentCid",
)

class SignatureRingBuffer:
    """Fixed-capacity ring buffer of `(tool, target_hash, error_hash)` signatures."""

    def __init__(self, max_size: int = DEFAULT_RING_BUFFER_SIZE) -> None:
        raw_size = DEFAULT_RING_BUFFER_SIZE if isinstance(max_size, bool) or not _is_finite_num(max_size) else max_size
        self.max_size = max(1, int(raw_size))
        self._buf: collections.deque[ToolSignature] = collections.deque(maxlen=self.max_size)

    def push(
        self,
        tool: str,
        target: str,
        error: str,
        *,
        is_already_hashed: bool = False,
    ) -> ToolSignature:
        norm_tool = str(tool or "unknown").strip().lower() or "unknown"
        t_hash = str(target) if is_already_hashed else stable_hash(target)
        e_hash = str(error) if is_already_hashed else stable_hash(error)
        sig: ToolSignature = (norm_tool, t_hash, e_hash)
        self._buf.append(sig)
        return sig

    def push_signature(self, sig: ToolSignature) -> ToolSignature:
        return self.push(sig[0], sig[1], sig[2], is_already_hashed=True)

    def signatures(self) -> list[ToolSignature]:
        return list(self._buf)

    def __len__(self) -> int:
        return len(self._buf)

    def max_repeat_count(self) -> tuple[ToolSignature | None, int]:
        if not self._buf:
            return None, 0
        counts = collections.Counter(self._buf)
        sig, count = counts.most_common(1)[0]
        return sig, count

    def detect_loop(self, threshold: int = DEFAULT_LOOP_THRESHOLD) -> dict[str, Any] | None:
        raw_thresh = DEFAULT_LOOP_THRESHOLD if isinstance(threshold, bool) or not _is_finite_num(threshold) else threshold
        limit = max(2, int(raw_thresh))
        sig, count = self.max_repeat_count()
        if sig is not None and count >= limit:
            return {
                "signature": list(sig),
                "tool": sig[0],
                "target_hash": sig[1],
                "error_hash": sig[2],
                "count": count,
                "threshold": limit,
            }
        return None


def _stringify_target(raw_target: Any) -> str:
    if isinstance(raw_target, str):
        return raw_target.strip()
    if raw_target is None:
        return ""
    try:
        return json.dumps(raw_target, sort_keys=True, ensure_ascii=True)
    except (TypeError, ValueError):
        return str(raw_target).strip()


def _extract_error_string(rec: dict[str, Any]) -> str:
    """Return a normalized non-empty error string if `rec` represents a tool failure."""
    for key in ("error", "error_message", "errorMessage", "stderr", "err", "exception"):
        val = rec.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    exit_code = rec.get("exit_code")
    if exit_code is None:
        exit_code = rec.get("exitCode")
    if _is_finite_num(exit_code) and int(exit_code) != 0:
        return f"exit_code={int(exit_code)}"
    if bool(rec.get("is_error")) or bool(rec.get("isError")):
        return "is_error=true"
    status = str(rec.get("status") or "").strip().lower()
    if status in ("error", "failed", "failure", "timeout"):
        return f"status={status}"
    return ""


def _iter_signature_records(obj: Any, *, include_non_errors: bool = False) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    if not isinstance(obj, dict):
        return out

    # Unwrap common nested containers such as `tool_calls` or `events`.
    for container_key in ("tool_calls", "calls", "events", "errors"):
        nested = obj.get(container_key)
        if isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict):
                    out.extend(_iter_signature_records(item, include_non_errors=include_non_errors))

    tool = ""
    for key in ("tool", "tool_name", "toolName", "name", "function"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            tool = val.strip()
            break
    if not tool:
        return out

    error_str = _extract_error_string(obj)
    if not error_str and not include_non_errors:
        return out

    target_val: Any = None
    for key in ("target", "path", "file_path", "filePath", "command", "CommandLine", "url", "args", "arguments", "input"):
        if key in obj and obj[key] is not None:
            target_val = obj[key]
            break
    out.append((tool, _stringify_target(target_val), error_str))
    return out


def _read_json_sidecar_text(path: pathlib.Path, *, max_bytes: int = 4 * 1024 * 1024) -> str:
    try:
        size = path.stat().st_size
        if size > max_bytes:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def extract_transcript_signatures(
    paths: list[pathlib.Path],
    *,
    max_size: int = DEFAULT_RING_BUFFER_SIZE,
    tail_bytes: int = 131072,
    include_non_errors: bool = False,
    start_offsets: dict[str, int] | None = None,
    max_json_bytes: int = 4 * 1024 * 1024,
) -> SignatureRingBuffer:
    """Populate a `SignatureRingBuffer` from child `transcript.jsonl` and JSON sidecar files."""
    ring = SignatureRingBuffer(max_size=max_size)
    safe_tail_bytes = 0 if isinstance(tail_bytes, bool) or not _is_finite_num(tail_bytes) else max(0, int(tail_bytes))
    safe_max_json_bytes = (
        0 if isinstance(max_json_bytes, bool) or not _is_finite_num(max_json_bytes) else max(0, int(max_json_bytes))
    )
    offsets = start_offsets or {}
    for raw_path in paths:
        p = pathlib.Path(raw_path)
        if not p.is_file():
            continue
        if p.suffix.lower() == ".json":
            text = _read_json_sidecar_text(p, max_bytes=safe_max_json_bytes)
            if not text.strip():
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            items = parsed if isinstance(parsed, list) else [parsed]
            for item in items:
                for tool, target, error in _iter_signature_records(item, include_non_errors=include_non_errors):
                    ring.push(tool, target, error)
        else:
            raw_off = offsets.get(os.path.normcase(str(p)), 0)
            start_off = 0 if isinstance(raw_off, bool) or not _is_finite_num(raw_off) else max(0, int(raw_off))
            text = _read_tail_text(p, tail_bytes=safe_tail_bytes, start_offset=start_off)
            if not text.strip():
                continue
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or not stripped.startswith("{"):
                    continue
                try:
                    item = json.loads(stripped)
                except ValueError:
                    continue
                for tool, target, error in _iter_signature_records(item, include_non_errors=include_non_errors):
                    ring.push(tool, target, error)
    return ring


def snapshot_subtree_progress(
    cid: str,
    active_descendants: list[str],
    *,
    entry: dict[str, Any] | None = None,
    shifts_dir: pathlib.Path | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    done_state: str = "",
) -> dict[str, Any]:
    """Capture a lightweight deterministic watermark over `cid` and its active descendants."""
    subtree_cids: list[str] = [cid]
    seen_mcids: set[str] = {cid}
    for d in active_descendants:
        if d and d not in seen_mcids:
            seen_mcids.add(d)
            subtree_cids.append(d)

    cards_map: dict[str, dict[str, Any]] = {}
    for sd in _collect_candidate_shifts_dirs(shifts_dir, entry=entry):
        cards_map.update(_load_shift_cards_map(sd))

    roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
    member_latest_mtime: dict[str, float | None] = {}
    member_slots: dict[str, str] = {}
    member_fps: list[tuple[Any, ...]] = []

    for mcid in subtree_cids:
        card = cards_map.get(mcid) or {}
        if mcid == cid and isinstance(entry, dict):
            member_entry: dict[str, Any] | None = entry
            member_slot = str(entry.get("slot") or card.get("slot") or "").strip()
        else:
            member_entry = card if isinstance(card, dict) else None
            member_slot = str(card.get("slot") or "").strip()
        member_slots[mcid] = member_slot

        safe_mcid = _safe_cid(mcid)
        max_mtime_ns = -1

        # 1. Transcript & sidecar files.
        tx_candidates: list[pathlib.Path] = list(
            find_child_transcript_paths(mcid, entry=member_entry, brain_roots=brain_roots)
        )
        for root in roots:
            tx_candidates.append(root / "brain" / safe_mcid / ".system_generated" / "logs" / "transcript.jsonl")
            tx_candidates.append(root / safe_mcid / ".system_generated" / "logs" / "transcript.jsonl")
        seen_tx: set[str] = set()
        tx_fp: list[tuple[str, int, int]] = []
        for p in tx_candidates:
            np = os.path.normcase(os.path.abspath(str(p)))
            if np in seen_tx:
                continue
            seen_tx.add(np)
            try:
                if not p.is_file():
                    continue
                stt = p.stat()
            except OSError:
                continue
            mtime_ns = int(stt.st_mtime_ns)
            if mtime_ns > max_mtime_ns:
                max_mtime_ns = mtime_ns
            tx_fp.append((np, int(stt.st_size), mtime_ns))
        tx_fp.sort()

        # 2. Steps directory fingerprint.
        step_names: list[str] = []
        step_count = 0
        step_max_mtime_ns = -1
        seen_step_dirs: set[str] = set()
        for root in roots:
            for sdir in (
                root / "brain" / safe_mcid / ".system_generated" / "steps",
                root / safe_mcid / ".system_generated" / "steps",
            ):
                nsd = os.path.normcase(os.path.abspath(str(sdir)))
                if nsd in seen_step_dirs or not sdir.is_dir():
                    continue
                seen_step_dirs.add(nsd)
                try:
                    entries = list(sdir.iterdir())
                except OSError:
                    continue
                for se in entries:
                    step_count += 1
                    step_names.append(se.name)
                    try:
                        sm = int(se.stat().st_mtime_ns)
                    except OSError:
                        continue
                    if sm > step_max_mtime_ns:
                        step_max_mtime_ns = sm
                    if sm > max_mtime_ns:
                        max_mtime_ns = sm
        step_names.sort()
        steps_fp = (step_count, step_max_mtime_ns, stable_hash(",".join(step_names)))

        # 3. Brain/swarm/subagents/tasks/scratch directories (non-recursive 1-level scan).
        b_count = 0
        b_size = 0
        b_max_mtime_ns = -1
        seen_b_files: set[str] = set()
        seen_b_dirs: set[str] = set()
        for root in roots:
            for base in (root / "brain" / safe_mcid, root / safe_mcid):
                for bdir in (
                    base,
                    base / ".system_generated" / "swarm",
                    base / ".system_generated" / "subagents",
                    base / ".system_generated" / "tasks",
                    base / "scratch",
                ):
                    nbd = os.path.normcase(os.path.abspath(str(bdir)))
                    if nbd in seen_b_dirs or not bdir.is_dir():
                        continue
                    seen_b_dirs.add(nbd)
                    try:
                        dir_items = list(bdir.iterdir())
                    except OSError:
                        continue
                    for item in dir_items:
                        nbf = os.path.normcase(os.path.abspath(str(item)))
                        if nbf in seen_b_files:
                            continue
                        try:
                            if not item.is_file():
                                continue
                            stt = item.stat()
                        except OSError:
                            continue
                        seen_b_files.add(nbf)
                        b_count += 1
                        b_size += int(stt.st_size)
                        bm = int(stt.st_mtime_ns)
                        if bm > b_max_mtime_ns:
                            b_max_mtime_ns = bm
                        if bm > max_mtime_ns:
                            max_mtime_ns = bm
        brain_fp = (b_count, b_size, b_max_mtime_ns)

        # 4. Member output_dir (direct files only).
        raw_out_dir = ""
        if mcid == cid and isinstance(entry, dict):
            raw_out_dir = str(entry.get("output_dir") or "").strip()
            if not raw_out_dir:
                raw_ds = str(entry.get("done_sentinel") or "").strip()
                if raw_ds:
                    raw_out_dir = str(pathlib.Path(raw_ds).parent)
        if not raw_out_dir and isinstance(card, dict):
            raw_out_dir = str(card.get("output_dir") or "").strip()
            if not raw_out_dir:
                raw_ds = str(card.get("done_sentinel") or "").strip()
                if raw_ds:
                    raw_out_dir = str(pathlib.Path(raw_ds).parent)

        o_count = 0
        o_size = 0
        o_max_mtime_ns = -1
        if raw_out_dir:
            out_path = pathlib.Path(raw_out_dir)
            if out_path.is_dir():
                try:
                    out_items = list(out_path.iterdir())
                except OSError:
                    out_items = []
                for oi in out_items:
                    try:
                        if not oi.is_file():
                            continue
                        stt = oi.stat()
                    except OSError:
                        continue
                    o_count += 1
                    o_size += int(stt.st_size)
                    om = int(stt.st_mtime_ns)
                    if om > o_max_mtime_ns:
                        o_max_mtime_ns = om
                    if om > max_mtime_ns:
                        max_mtime_ns = om
        out_fp = (o_count, o_size, o_max_mtime_ns)

        member_latest_mtime[mcid] = (max_mtime_ns / 1e9) if max_mtime_ns >= 0 else None
        member_fps.append((mcid, tuple(tx_fp), steps_fp, brain_fp, out_fp))

    member_fps.sort(key=lambda item: item[0])
    watermark = (tuple(sorted(active_descendants)), str(done_state or ""), tuple(member_fps))
    return {
        "watermark": watermark,
        "subtree_cids": subtree_cids,
        "active_descendants": list(active_descendants),
        "member_latest_mtime": member_latest_mtime,
        "member_slots": member_slots,
    }


def evaluate_stall_idle(
    slot: str,
    cid: str,
    *,
    conv_state: str,
    last_progress_ts: float,
    now_ts: float,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    liveness: dict[str, Any] | None = None,
    nonblocking: bool = False,
) -> dict[str, Any] | None:
    """Emit a typed `STALL_IDLE` event when IDLE beyond `stall_seconds` with no active descendants."""
    if conv_state != "IDLE":
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_idle",
            consumer_id="supervisor.stall_idle_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "not_idle"},
            nonblocking=nonblocking,
        )
        return None
    if isinstance(liveness, dict) and bool(liveness.get("busy")):
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_idle",
            consumer_id="supervisor.stall_idle_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state, "busy": True},
            after={"event": None, "reason": "liveness_busy"},
            nonblocking=nonblocking,
        )
        return None
    if not (_is_finite_num(now_ts) and _is_finite_num(last_progress_ts)):
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_idle",
            consumer_id="supervisor.stall_idle_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "non_finite_timestamp"},
            nonblocking=nonblocking,
        )
        return None
    if float(now_ts) < 0 or float(last_progress_ts) < 0:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_idle",
            consumer_id="supervisor.stall_idle_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "negative_timestamp"},
            nonblocking=nonblocking,
        )
        return None
    if not _is_finite_num(stall_seconds) or float(stall_seconds) < 0:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_idle",
            consumer_id="supervisor.stall_idle_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "invalid_stall_seconds"},
            nonblocking=nonblocking,
        )
        return None
    idle_for = max(0.0, float(now_ts) - float(last_progress_ts))
    threshold = max(0.0, float(stall_seconds))
    if idle_for < threshold:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_idle",
            consumer_id="supervisor.stall_idle_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
            effective=True,
            before={"slot": slot, "cid": cid, "idle_seconds": round(idle_for, 3), "stall_seconds": threshold},
            after={"event": None, "stalled": False},
            nonblocking=nonblocking,
        )
        return None
    evt = build_supervisor_event(
        EVENT_STALL_IDLE,
        slot=slot,
        conversation_id=cid,
        detail=f"IDLE for {idle_for:.1f}s >= stall_seconds={threshold:.1f}s with no active descendants",
        data={
            "idle_seconds": round(idle_for, 3),
            "stall_seconds": threshold,
            "liveness": dict(liveness) if isinstance(liveness, dict) else {"busy": False},
        },
    )
    _emit_supervisor_decision_effect(
        module_name="stall",
        action="evaluate_stall_idle",
        consumer_id="supervisor.stall_idle_consumer",
        activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_idle",
        effective=True,
        before={"slot": slot, "cid": cid, "idle_seconds": round(idle_for, 3), "stall_seconds": threshold},
        after={"event": EVENT_STALL_IDLE, "stalled": True, "idle_seconds": round(idle_for, 3)},
        receipt_id=str(evt.get("event_id") or f"{EVENT_STALL_IDLE}:{slot}:{cid}"),
    )
    return evt


def evaluate_stall_subtree(
    slot: str,
    cid: str,
    *,
    conv_state: str,
    last_subtree_progress_ts: float,
    now_ts: float,
    stall_seconds: float = DEFAULT_SUBTREE_STALL_SECONDS,
    liveness: dict[str, Any] | None = None,
    subtree_snapshot: dict[str, Any] | None = None,
    only_done: bool = False,
    subtree_bg_task_busy: bool = False,
    nonblocking: bool = False,
) -> dict[str, Any] | None:
    """Emit a typed `STALL_SUBTREE` event when a busy subtree makes zero progress beyond `stall_seconds`."""
    if conv_state != "IDLE":
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "not_idle"},
            nonblocking=nonblocking,
        )
        return None
    live = liveness or {}
    if subtree_bg_task_busy or bool(live.get("background_task_busy")):
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=False,
            before={"slot": slot, "cid": cid, "bg_task_busy": True},
            after={"event": None, "reason": "background_task_busy"},
            nonblocking=nonblocking,
        )
        return None
    if not (bool(live.get("children_busy")) or bool(live.get("swarm_busy"))):
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=False,
            before={"slot": slot, "cid": cid, "children_busy": False, "swarm_busy": False},
            after={"event": None, "reason": "subtree_not_busy"},
            nonblocking=nonblocking,
        )
        return None
    if not (_is_finite_num(now_ts) and _is_finite_num(last_subtree_progress_ts)):
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "non_finite_timestamp"},
            nonblocking=nonblocking,
        )
        return None
    if float(now_ts) < 0 or float(last_subtree_progress_ts) < 0:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "negative_timestamp"},
            nonblocking=nonblocking,
        )
        return None
    if not _is_finite_num(stall_seconds) or float(stall_seconds) < 0:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=False,
            before={"slot": slot, "cid": cid, "conv_state": conv_state},
            after={"event": None, "reason": "invalid_stall_seconds"},
            nonblocking=nonblocking,
        )
        return None
    idle_age_s = max(0.0, float(now_ts) - float(last_subtree_progress_ts))
    threshold = max(0.0, float(stall_seconds))
    if idle_age_s < threshold:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_stall_subtree",
            consumer_id="supervisor.stall_subtree_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
            effective=True,
            before={"slot": slot, "cid": cid, "idle_age_s": round(max(0.0, idle_age_s), 3), "stall_seconds": threshold},
            after={"event": None, "stalled": False},
            nonblocking=nonblocking,
        )
        return None

    active_desc = list(live.get("active_descendants") or [])
    snap = subtree_snapshot or {}
    member_mtimes = dict(snap.get("member_latest_mtime") or {})
    member_slots = dict(snap.get("member_slots") or {})
    if active_desc:
        known = [
            (float(member_mtimes[d]), -idx, d)
            for idx, d in enumerate(active_desc)
            if _is_finite_num(member_mtimes.get(d)) and float(member_mtimes[d]) >= 0
        ]
        offending_cid = min(known)[2] if known else active_desc[-1]
    else:
        offending_cid = cid
    offending_slot = member_slots.get(offending_cid) or (slot if offending_cid == cid else "")
    subtree_cids = list(snap.get("subtree_cids") or ([cid] + active_desc))
    liveness_reason = str(live.get("reason") or "")

    evt = build_supervisor_event(
        EVENT_STALL_SUBTREE,
        slot=slot,
        conversation_id=cid,
        detail=(
            f"Subtree stalled for {idle_age_s:.1f}s >= stall_seconds={threshold:.1f}s "
            f"(offending_cid={offending_cid}, reason={liveness_reason})"
        ),
        data={
            "slot": slot,
            "conversation_id": cid,
            "offending_cid": offending_cid,
            "offending_slot": offending_slot,
            "last_activity_age_s": round(max(0.0, idle_age_s), 3),
            "stall_seconds": threshold,
            "active_descendants": active_desc,
            "subtree_cids": subtree_cids,
            "subtree_step_delta": 0,
            "only_done": bool(only_done),
            "liveness_reason": liveness_reason,
        },
    )
    _emit_supervisor_decision_effect(
        module_name="stall",
        action="evaluate_stall_subtree",
        consumer_id="supervisor.stall_subtree_consumer",
        activation_mechanism="fractalpus.supervisor.stall:evaluate_stall_subtree",
        effective=True,
        before={"slot": slot, "cid": cid, "idle_age_s": round(max(0.0, idle_age_s), 3), "stall_seconds": threshold},
        after={"event": EVENT_STALL_SUBTREE, "stalled": True, "offending_cid": offending_cid},
        receipt_id=str(evt.get("event_id") or f"{EVENT_STALL_SUBTREE}:{slot}:{offending_cid}"),
    )
    return evt


def evaluate_blast_quarantine(
    slot: str,
    cid: str,
    *,
    owned_globs: list[str] | None,
    touched_files: list[str] | None,
    peer_entries: list[dict[str, Any]] | None = None,
    normalize_glob_fn: Callable[[str], str] | None = None,
    globs_overlap_fn: Callable[[str, str], bool] | None = None,
) -> dict[str, Any] | None:
    """Airlock minimum-cut quarantine check on `owned_globs` and touched files.

    Detects:
      1. `out_of_scope_files`: touched files that fall outside every declared `owned_glob`.
      2. `conflicting_globs`: declared `owned_globs` that overlap an active (non-retired) peer's globs.

    Returns a typed `BLAST_QUARANTINE` event dict with the minimal cut set, or `None` if clean.
    """
    norm_fn = normalize_glob_fn or _default_normalize_owned_glob
    overlap_fn = globs_overlap_fn or _default_globs_may_overlap

    clean_owned: list[str] = []
    invalid_globs: list[str] = []
    for raw_g in (owned_globs or []):
        s = str(raw_g or "").strip()
        if not s:
            continue
        try:
            clean_owned.append(norm_fn(s))
        except ValueError:
            invalid_globs.append(s)

    if not clean_owned and not invalid_globs:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_blast_quarantine",
            consumer_id="supervisor.blast_quarantine_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_blast_quarantine",
            effective=False,
            before={"slot": slot, "cid": cid, "owned_globs_count": 0},
            after={"quarantined": False, "reason": "no_owned_globs"},
        )
        return None

    out_of_scope: list[str] = []
    if clean_owned:
        for raw_f in (touched_files or []):
            sf = str(raw_f or "").strip()
            if not sf:
                continue
            try:
                norm_f = norm_fn(sf)
            except ValueError:
                out_of_scope.append(sf)
                continue
            if not any(_path_matches_glob(norm_f, g, normalize_glob_fn=norm_fn) for g in clean_owned):
                out_of_scope.append(norm_f)

    conflicting_globs: list[dict[str, str]] = []
    if clean_owned and peer_entries:
        for peer in peer_entries:
            if not isinstance(peer, dict) or is_retired_entry(peer):
                continue
            peer_slot = str(peer.get("slot") or "").strip()
            peer_cid = str(peer.get("conversation_id") or "").strip()
            if (slot and peer_slot == slot) or (cid and peer_cid == cid):
                continue
            for raw_pg in (peer.get("owned_globs") or []):
                spg = str(raw_pg or "").strip()
                if not spg:
                    continue
                try:
                    npg = norm_fn(spg)
                except ValueError:
                    continue
                for og in clean_owned:
                    try:
                        if overlap_fn(og, npg):
                            conflicting_globs.append({
                                "owned_glob": og,
                                "peer_slot": peer_slot,
                                "peer_glob": npg,
                            })
                    except ValueError:
                        continue

    if not out_of_scope and not conflicting_globs and not invalid_globs:
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_blast_quarantine",
            consumer_id="supervisor.blast_quarantine_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_blast_quarantine",
            effective=True,
            before={"slot": slot, "cid": cid, "owned_globs_count": len(clean_owned), "touched_count": len(touched_files or [])},
            after={"quarantined": False, "cut_globs": []},
        )
        return None

    cut_globs: list[str] = sorted({
        *out_of_scope,
        *(c["owned_glob"] for c in conflicting_globs),
        *(c["peer_glob"] for c in conflicting_globs),
        *invalid_globs,
    })
    reasons: list[str] = []
    if out_of_scope:
        reasons.append(f"out_of_scope_files={len(out_of_scope)}")
    if conflicting_globs:
        reasons.append(f"conflicting_globs={len(conflicting_globs)}")
    if invalid_globs:
        reasons.append(f"invalid_globs={len(invalid_globs)}")

    evt = build_supervisor_event(
        EVENT_BLAST_QUARANTINE,
        slot=slot,
        conversation_id=cid,
        detail=f"Airlock minimum-cut triggered ({', '.join(reasons)})",
        data={
            "quarantined": True,
            "owned_globs": clean_owned,
            "out_of_scope_files": sorted(set(out_of_scope)),
            "conflicting_globs": conflicting_globs,
            "invalid_globs": invalid_globs,
            "cut_globs": cut_globs,
        },
    )
    _emit_supervisor_decision_effect(
        module_name="stall",
        action="evaluate_blast_quarantine",
        consumer_id="supervisor.blast_quarantine_consumer",
        activation_mechanism="fractalpus.supervisor.stall:evaluate_blast_quarantine",
        effective=True,
        before={"slot": slot, "cid": cid, "owned_globs_count": len(clean_owned), "touched_count": len(touched_files or [])},
        after={"quarantined": True, "cut_globs_count": len(cut_globs), "reasons": reasons},
        receipt_id=str(evt.get("event_id") or f"{EVENT_BLAST_QUARANTINE}:{slot}:{cid}"),
    )
    return evt


class RestartBudget:
    """Budgeted `one_for_one` restart tracker preventing infinite restart storms."""

    def __init__(self, max_restarts: int = 0) -> None:
        self.max_restarts = max(0, int(max_restarts))
        self.counts: dict[str, int] = {}
        self.history: list[dict[str, Any]] = []

    def count_for(self, slot: str) -> int:
        return self.counts.get(str(slot), 0)

    def remaining(self, slot: str) -> int:
        return max(0, self.max_restarts - self.count_for(slot))

    def can_restart(self, slot: str) -> bool:
        return self.count_for(slot) < self.max_restarts

    def record_restart(self, slot: str, old_cid: str, new_cid: str, reason: str) -> dict[str, Any]:
        s = str(slot)
        self.counts[s] = self.counts.get(s, 0) + 1
        rec = {
            "slot": s,
            "attempt": self.counts[s],
            "max_restarts": self.max_restarts,
            "old_conversation_id": str(old_cid),
            "new_conversation_id": str(new_cid),
            "reason": str(reason),
            "timestamp_utc": _utc_now_iso(),
        }
        self.history.append(rec)
        return rec


def attempt_one_for_one_restart(
    entry: dict[str, Any],
    *,
    reason: str,
    budget: RestartBudget,
    restart_fn: Callable[[dict[str, Any], str], str] | None = None,
) -> dict[str, Any]:
    """Attempt a budgeted `one_for_one` restart for a single failing child entry.

    Mutates `entry["conversation_id"]` and appends the previous ID to
    `entry["previous_conversation_ids"]` only when `restart_fn` succeeds.
    """
    slot = str(entry.get("slot") or "")
    old_cid = str(entry.get("conversation_id") or "")
    if not budget.can_restart(slot):
        evt = build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"Restart budget exhausted ({budget.count_for(slot)}/{budget.max_restarts}) for reason={reason}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
            },
        )
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="attempt_one_for_one_restart",
            consumer_id="supervisor.restart_consumer",
            activation_mechanism="fractalpus.supervisor.stall:attempt_one_for_one_restart",
            effective=False,
            before={"slot": slot, "conversation_id": old_cid, "attempts": budget.count_for(slot)},
            after={"event": EVENT_RESTART_EXHAUSTED, "reason": "budget_exhausted"},
            receipt_id=str(evt.get("event_id") or f"{EVENT_RESTART_EXHAUSTED}:{slot}:{old_cid}"),
        )
        return evt
    if restart_fn is None:
        evt = build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"No restart callback configured (budget {budget.count_for(slot)}/{budget.max_restarts}) for reason={reason}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
                "missing_callback": True,
            },
        )
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="attempt_one_for_one_restart",
            consumer_id="supervisor.restart_consumer",
            activation_mechanism="fractalpus.supervisor.stall:attempt_one_for_one_restart",
            effective=False,
            before={"slot": slot, "conversation_id": old_cid, "attempts": budget.count_for(slot)},
            after={"event": EVENT_RESTART_EXHAUSTED, "reason": "missing_callback"},
            receipt_id=str(evt.get("event_id") or f"{EVENT_RESTART_EXHAUSTED}:{slot}:{old_cid}"),
        )
        return evt
    try:
        new_cid = str(restart_fn(entry, reason) or "").strip()
    except Exception as exc:
        evt = build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"Restart callback failed for reason={reason}: {exc}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
                "error": str(exc),
            },
        )
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="attempt_one_for_one_restart",
            consumer_id="supervisor.restart_consumer",
            activation_mechanism="fractalpus.supervisor.stall:attempt_one_for_one_restart",
            effective=False,
            before={"slot": slot, "conversation_id": old_cid, "attempts": budget.count_for(slot)},
            after={"event": EVENT_RESTART_EXHAUSTED, "reason": "callback_error", "error": str(exc)},
            receipt_id=str(evt.get("event_id") or f"{EVENT_RESTART_EXHAUSTED}:{slot}:{old_cid}"),
            crash_count=1,
        )
        return evt
    if not new_cid:
        evt = build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"Restart callback returned empty conversation_id for reason={reason}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
            },
        )
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="attempt_one_for_one_restart",
            consumer_id="supervisor.restart_consumer",
            activation_mechanism="fractalpus.supervisor.stall:attempt_one_for_one_restart",
            effective=False,
            before={"slot": slot, "conversation_id": old_cid, "attempts": budget.count_for(slot)},
            after={"event": EVENT_RESTART_EXHAUSTED, "reason": "empty_new_cid"},
            receipt_id=str(evt.get("event_id") or f"{EVENT_RESTART_EXHAUSTED}:{slot}:{old_cid}"),
        )
        return evt
    rec = budget.record_restart(slot, old_cid, new_cid, reason)
    prev = list(entry.get("previous_conversation_ids") or [])
    if old_cid:
        prev.append(old_cid)
    entry["previous_conversation_ids"] = prev
    entry["conversation_id"] = new_cid
    evt = build_supervisor_event(
        EVENT_RESTART_TRIGGERED,
        slot=slot,
        conversation_id=new_cid,
        detail=f"one_for_one restart {rec['attempt']}/{budget.max_restarts}: {old_cid} -> {new_cid} ({reason})",
        data={**rec, "strategy": "one_for_one"},
    )
    _emit_supervisor_decision_effect(
        module_name="stall",
        action="attempt_one_for_one_restart",
        consumer_id="supervisor.restart_consumer",
        activation_mechanism="fractalpus.supervisor.stall:attempt_one_for_one_restart",
        effective=True,
        before={"slot": slot, "conversation_id": old_cid, "attempts": rec["attempt"] - 1},
        after={"event": EVENT_RESTART_TRIGGERED, "conversation_id": new_cid, "attempts": rec["attempt"]},
        receipt_id=str(evt.get("event_id") or f"{EVENT_RESTART_TRIGGERED}:{slot}:{new_cid}"),
    )
    return evt


class ZeroPollStallDetector:
    """Event-driven progress/stall tracker using `threading.Event` and observer callbacks."""

    def __init__(
        self,
        slot: str,
        cid: str,
        *,
        stall_seconds: float = DEFAULT_STALL_SECONDS,
        last_progress_ts: float | None = None,
        on_stall: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.slot = str(slot)
        self.cid = str(cid)
        self.stall_seconds = (
            float(stall_seconds)
            if _is_finite_num(stall_seconds) and float(stall_seconds) >= 0
            else float(DEFAULT_STALL_SECONDS)
        )
        self.last_progress_ts = time.time() if last_progress_ts is None else float(last_progress_ts)
        self.last_detail: str = ""
        self.last_event_kind: str = ""
        self.last_event_ts: float | None = None
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._observers: list[Callable[[dict[str, Any]], None]] = []
        if on_stall is not None:
            self.register_observer(on_stall)

    def register_observer(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._observers.append(callback)

    def notify_progress(self, now_ts: float | None = None, *, detail: str = "") -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            if _is_finite_num(ts) and ts >= 0 and (
                not _is_finite_num(self.last_progress_ts) or ts >= self.last_progress_ts
            ):
                self.last_progress_ts = ts
            self.last_detail = str(detail)
        self._event.set()

    def notify_event(self, event_kind: str = "check", *, now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            self.last_event_kind = str(event_kind)
            if _is_finite_num(ts) and ts >= 0:
                self.last_event_ts = ts
        self._event.set()

    def wait_for_event(self, timeout_s: float | None = None) -> bool:
        signaled = self._event.wait(timeout=timeout_s)
        if signaled:
            self._event.clear()
            return True
        return False

    def check_stall(
        self,
        *,
        conv_state: str = "IDLE",
        now_ts: float | None = None,
        liveness: dict[str, Any] | None = None,
        subtree_snapshot: dict[str, Any] | None = None,
        nonblocking: bool = False,
    ) -> dict[str, Any] | None:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            last_ts = self.last_progress_ts
        subtree_busy = isinstance(liveness, dict) and (
            bool(liveness.get("children_busy")) or bool(liveness.get("swarm_busy"))
        )
        if subtree_busy:
            evt = evaluate_stall_subtree(
                self.slot,
                self.cid,
                conv_state=conv_state,
                last_subtree_progress_ts=last_ts,
                now_ts=now,
                stall_seconds=self.stall_seconds,
                liveness=liveness,
                subtree_snapshot=subtree_snapshot,
                nonblocking=nonblocking,
            )
        else:
            evt = evaluate_stall_idle(
                self.slot,
                self.cid,
                conv_state=conv_state,
                last_progress_ts=last_ts,
                now_ts=now,
                stall_seconds=self.stall_seconds,
                liveness=liveness,
                nonblocking=nonblocking,
            )
        if evt is not None:
            with self._lock:
                observers = list(self._observers)
            for callback in observers:
                callback(evt)
        return evt


def evaluate_and_rescue_stalled_daemon(
    slot: str,
    cid: str,
    *,
    daemon_name: str,
    audit_log: pathlib.Path,
    conv_state: str = "IDLE",
    last_progress_ts: float = 0.0,
    now_ts: float | None = None,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    liveness: dict[str, Any] | None = None,
    subtree_snapshot: dict[str, Any] | None = None,
    target_pid: int | None = None,
    pid_lock: SingletonPidLock | None = None,
    inspector: ProcessInspector | None = None,
    repo_root: pathlib.Path | None = None,
    protected_worktrees: Sequence[pathlib.Path | str] = (),
    restart_argv: Sequence[str] | None = None,
    popen_factory: Callable[..., Any] | None = None,
    watchdog: ZeroPollCrashRescueWatchdog | None = None,
    entry: dict[str, Any] | None = None,
    restart_budget: RestartBudget | None = None,
    restart_fn: Callable[[dict[str, Any], str], str] | None = None,
    force_dead_check: bool = False,
    nonblocking: bool = False,
) -> dict[str, Any]:
    """Evaluate stall or dead-daemon state and trigger crash-rescue and optional one-for-one restart."""
    now = time.time() if now_ts is None else float(now_ts)
    subtree_busy = isinstance(liveness, dict) and (
        bool(liveness.get("children_busy")) or bool(liveness.get("swarm_busy"))
    )
    if subtree_busy:
        stall_event = evaluate_stall_subtree(
            slot,
            cid,
            conv_state=conv_state,
            last_subtree_progress_ts=last_progress_ts,
            now_ts=now,
            stall_seconds=stall_seconds,
            liveness=liveness,
            subtree_snapshot=subtree_snapshot,
            nonblocking=nonblocking,
        )
    else:
        stall_event = evaluate_stall_idle(
            slot,
            cid,
            conv_state=conv_state,
            last_progress_ts=last_progress_ts,
            now_ts=now,
            stall_seconds=stall_seconds,
            liveness=liveness,
            nonblocking=nonblocking,
        )

    effective_pid = target_pid
    if effective_pid is None and pid_lock is not None:
        read_pid_fn = getattr(pid_lock, "read_pid", None)
        if callable(read_pid_fn):
            try:
                effective_pid = read_pid_fn()
            except Exception:
                effective_pid = None
    if isinstance(effective_pid, bool) or not isinstance(effective_pid, int) or effective_pid <= 0:
        effective_pid = None

    dead_detected = bool(force_dead_check)
    if not dead_detected and effective_pid is not None and inspector is not None:
        is_alive_fn = getattr(inspector, "is_alive", None)
        if callable(is_alive_fn):
            try:
                dead_detected = not bool(is_alive_fn(effective_pid))
            except Exception:
                dead_detected = False

    rescue_receipt: CrashRescueReceipt | None = None
    restart_event: dict[str, Any] | None = None
    forensics_snapshot: dict[str, Any] | None = None

    if stall_event is not None or dead_detected:
        forensics_snapshot = build_stall_forensics_snapshot(
            slot=slot,
            cid=cid,
            daemon_name=daemon_name,
            conv_state=conv_state,
            last_progress_ts=last_progress_ts,
            now_ts=now,
            stall_seconds=stall_seconds,
            liveness=liveness,
            target_pid=effective_pid,
            dead_detected=dead_detected,
            protected_worktrees=protected_worktrees,
        )
        reason = (
            str(stall_event.get("detail") or stall_event.get("event") or "stall_detected")
            if stall_event is not None
            else "dead_daemon_detected"
        )
        if watchdog is not None:
            watchdog.notify_event(
                "stall_rescue",
                target_pid=effective_pid,
                wedged=bool(stall_event is not None),
                reason=reason,
                restart_argv=restart_argv,
                popen_factory=popen_factory,
            )
            receipts = watchdog.drain_and_rescue()
            rescue_receipt = receipts[-1] if receipts else None
        else:
            rescue_receipt = rescue_wedged_or_dead_daemon(
                daemon_name,
                Path(audit_log),
                target_pid=effective_pid,
                pid_lock=pid_lock,
                inspector=inspector,
                repo_root=repo_root,
                protected_worktrees=protected_worktrees,
                wedged=bool(stall_event is not None),
                reason=reason,
                restart_argv=restart_argv,
                popen_factory=popen_factory,
            )
        if entry is not None and restart_budget is not None and restart_fn is not None:
            restart_event = attempt_one_for_one_restart(
                entry,
                reason=reason,
                budget=restart_budget,
                restart_fn=restart_fn,
            )

    result: dict[str, Any] = {
        "stalled": bool(stall_event is not None),
        "stall_event": stall_event,
        "rescue_receipt": rescue_receipt,
        "restart_event": restart_event,
    }
    if forensics_snapshot is not None:
        result["forensics"] = forensics_snapshot
    return result


def _extract_parent_cid(entry: dict[str, Any] | None) -> str:
    """Return the first non-empty parent conversation ID recorded on a shift card."""
    if not isinstance(entry, dict):
        return ""
    for key in _PARENT_CID_KEYS:
        val = str(entry.get(key) or "").strip()
        if val:
            return val
    return ""


def _resolve_card_worktree_path(entry: dict[str, Any] | None) -> pathlib.Path | None:
    """Return a card's configured worktree path when present."""
    if not isinstance(entry, dict):
        return None
    for key in ("worktree_path", "worktree", "cwd", "repo_root"):
        raw = str(entry.get(key) or "").strip()
        if raw:
            return pathlib.Path(raw)
    return None


def _has_done_sentinel(
    entry: dict[str, Any] | None,
    *,
    worktree_path: str | Path | None = None,
) -> bool:
    """Return True if a shift card or worktree already has a DONE.json sentinel."""
    candidates: list[pathlib.Path] = []
    if isinstance(entry, dict):
        raw_ds = str(entry.get("done_sentinel") or "").strip()
        if raw_ds:
            candidates.append(pathlib.Path(raw_ds))
        raw_out = str(entry.get("output_dir") or "").strip()
        if raw_out:
            candidates.append(pathlib.Path(raw_out) / _DONE_SENTINEL_FILENAME)
    if worktree_path is not None:
        candidates.append(pathlib.Path(worktree_path) / _DONE_SENTINEL_FILENAME)
    card_wt = _resolve_card_worktree_path(entry)
    if card_wt is not None:
        candidates.append(card_wt / _DONE_SENTINEL_FILENAME)

    for cand in candidates:
        try:
            if cand.is_file():
                return True
        except OSError:
            continue
    return False


def _inspect_worktree_progress(
    worktree_path: str | Path | None,
    *,
    base_ref: str = "origin/main",
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Inspect a git worktree for uncommitted changes or commits ahead of ``base_ref``."""
    empty: dict[str, Any] = {
        "checked": False,
        "worktree_path": str(worktree_path) if worktree_path is not None else "",
        "base_ref": base_ref,
        "is_dirty": False,
        "dirty_files_count": 0,
        "commits_ahead": 0,
    }
    if worktree_path is None:
        return empty
    wt = pathlib.Path(worktree_path)
    if not wt.is_dir():
        return empty
    if not (wt / ".git").exists():
        return empty

    dirty_files_count = 0
    commits_ahead = 0
    effective_base = base_ref
    kwargs = windows_silent_subprocess_kwargs()
    try:
        st_proc = subprocess.run(
            ["git", "-C", str(wt), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **kwargs,
        )
        if st_proc.returncode == 0:
            dirty_lines = [ln for ln in st_proc.stdout.splitlines() if ln.strip()]
            dirty_files_count = len(dirty_lines)
        else:
            return empty
    except (OSError, subprocess.SubprocessError):
        return empty

    for cand_base in (base_ref, "main", "HEAD~0"):
        try:
            rev_proc = subprocess.run(
                ["git", "-C", str(wt), "rev-list", "--count", f"{cand_base}..HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
                **kwargs,
            )
            if rev_proc.returncode == 0:
                raw_cnt = rev_proc.stdout.strip()
                if raw_cnt.isdigit():
                    commits_ahead = int(raw_cnt)
                    effective_base = cand_base
                break
        except (OSError, subprocess.SubprocessError):
            break

    return {
        "checked": True,
        "worktree_path": str(wt),
        "base_ref": effective_base,
        "is_dirty": dirty_files_count > 0,
        "dirty_files_count": dirty_files_count,
        "commits_ahead": commits_ahead,
    }


def _latest_transcript_mtime(
    cid: str,
    *,
    entry: dict[str, Any] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
) -> float | None:
    """Return the newest transcript/sidecar mtime (epoch seconds) for ``cid``, if any."""
    candidates: list[pathlib.Path] = list(
        find_child_transcript_paths(cid, entry=entry, brain_roots=brain_roots)
    )
    if cid:
        safe_cid = _safe_cid(cid)
        roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
        for root in roots:
            candidates.append(
                root / safe_cid / ".system_generated" / "logs" / "transcript.jsonl"
            )
    latest: float | None = None
    for path in candidates:
        try:
            if not path.is_file():
                continue
            mtime = float(path.stat().st_mtime)
        except OSError:
            continue
        if latest is None or mtime > latest:
            latest = mtime
    return latest


def evaluate_dropped_wakeup_stall(
    slot: str,
    cid: str,
    *,
    entry: dict[str, Any] | None = None,
    worktree_path: str | Path | None = None,
    base_ref: str = "origin/main",
    brain_roots: list[pathlib.Path] | None = None,
    now_ts: float | None = None,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    last_heartbeat_ts: float | None = None,
    done_present: bool | None = None,
    worktree_state: dict[str, Any] | None = None,
    transcript_mtime: float | None = None,
    nonblocking: bool = False,
) -> dict[str, Any] | None:
    """Detect dropped-wakeup stalls and emit a structured ``STALL_RESCUE`` event.

    Triggers when ALL hold:
      1. The shift card is active (not retired/completed/archived).
      2. ``DONE.json`` sentinel is missing.
      3. At least one stall indicator is present:
         - Transcript mtime is idle >= ``stall_seconds``; OR
         - Worktree is dirty OR has commits ahead of base AND transcript/heartbeat
           is not freshly active (idle >= ``stall_seconds`` or unavailable).
    """
    if isinstance(entry, dict) and is_retired_entry(entry):
        return None

    has_done = (
        bool(done_present)
        if done_present is not None
        else _has_done_sentinel(entry, worktree_path=worktree_path)
    )
    if has_done:
        return None

    if not _is_finite_num(stall_seconds) or float(stall_seconds) < 0:
        return None
    threshold = max(0.0, float(stall_seconds))
    now = time.time() if now_ts is None else float(now_ts)
    if not _is_finite_num(now) or now < 0:
        return None

    wt_path = worktree_path if worktree_path is not None else _resolve_card_worktree_path(entry)
    wt_info = (
        dict(worktree_state)
        if isinstance(worktree_state, dict)
        else _inspect_worktree_progress(wt_path, base_ref=base_ref)
    )
    is_dirty = bool(wt_info.get("is_dirty"))
    dirty_files_count = int(wt_info.get("dirty_files_count") or 0)
    commits_ahead = int(wt_info.get("commits_ahead") or 0)

    eff_tx_mtime = (
        float(transcript_mtime)
        if _is_finite_num(transcript_mtime) and float(transcript_mtime) >= 0
        else _latest_transcript_mtime(cid, entry=entry, brain_roots=brain_roots)
    )
    transcript_age_s: float | None = (
        max(0.0, now - eff_tx_mtime) if eff_tx_mtime is not None else None
    )
    heartbeat_age_s: float | None = (
        max(0.0, now - float(last_heartbeat_ts))
        if _is_finite_num(last_heartbeat_ts) and float(last_heartbeat_ts) >= 0
        else None
    )

    signals: list[str] = []
    if is_dirty:
        signals.append("dirty_worktree")
    if commits_ahead > 0:
        signals.append("commits_ahead")
    idle_tx = transcript_age_s is not None and transcript_age_s >= threshold
    if idle_tx:
        signals.append("idle_transcript")

    effective_idle_s = transcript_age_s if transcript_age_s is not None else heartbeat_age_s
    worktree_stalled = (is_dirty or commits_ahead > 0) and (
        effective_idle_s is None or effective_idle_s >= threshold
    )

    if not (idle_tx or worktree_stalled):
        _emit_supervisor_decision_effect(
            module_name="stall",
            action="evaluate_dropped_wakeup_stall",
            consumer_id="supervisor.stall_rescue_consumer",
            activation_mechanism="fractalpus.supervisor.stall:evaluate_dropped_wakeup_stall",
            effective=False,
            before={"slot": slot, "cid": cid, "signals": signals, "stall_seconds": threshold},
            after={"event": None, "stalled": False},
            nonblocking=nonblocking,
        )
        return None

    parent_cid = _extract_parent_cid(entry)
    detail_parts = [f"signals={','.join(signals)}"]
    if transcript_age_s is not None:
        detail_parts.append(f"transcript_age_s={transcript_age_s:.1f}s")
    if heartbeat_age_s is not None:
        detail_parts.append(f"heartbeat_age_s={heartbeat_age_s:.1f}s")
    if is_dirty:
        detail_parts.append(f"dirty_files={dirty_files_count}")
    if commits_ahead > 0:
        detail_parts.append(f"commits_ahead={commits_ahead}")

    evt: dict[str, Any] = {
        "schema_version": 1,
        "event": EVENT_STALL_RESCUE,
        "event_id": f"{EVENT_STALL_RESCUE}:{slot}:{cid}",
        "timestamp_utc": _utc_now_iso(),
        "slot": str(slot),
        "conversation_id": str(cid),
        "detail": (
            f"Dropped-wakeup stall detected (missing DONE.json, "
            f"{', '.join(detail_parts)}, threshold={threshold:.1f}s)"
        ),
        "data": {
            "slot": slot,
            "conversation_id": cid,
            "parent_cid": parent_cid,
            "signals": signals,
            "is_dirty": is_dirty,
            "dirty_files_count": dirty_files_count,
            "commits_ahead": commits_ahead,
            "base_ref": str(wt_info.get("base_ref") or base_ref),
            "worktree_path": str(wt_info.get("worktree_path") or (str(wt_path) if wt_path else "")),
            "transcript_age_s": round(transcript_age_s, 3) if transcript_age_s is not None else None,
            "heartbeat_age_s": round(heartbeat_age_s, 3) if heartbeat_age_s is not None else None,
            "stall_seconds": threshold,
            "done_present": False,
        },
    }
    _emit_supervisor_decision_effect(
        module_name="stall",
        action="evaluate_dropped_wakeup_stall",
        consumer_id="supervisor.stall_rescue_consumer",
        activation_mechanism="fractalpus.supervisor.stall:evaluate_dropped_wakeup_stall",
        effective=True,
        before={"slot": slot, "cid": cid, "signals": signals, "stall_seconds": threshold},
        after={"event": EVENT_STALL_RESCUE, "stalled": True, "parent_cid": parent_cid},
        receipt_id=str(evt.get("event_id") or f"{EVENT_STALL_RESCUE}:{slot}:{cid}"),
        nonblocking=nonblocking,
    )
    return evt
