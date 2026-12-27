"""Trigger B: Delta-watermarked wave telemetry harvester.

Tracks per-file inode, byte offset, head SHA-256, and tail SHA-256 in
`<ops_dir>/rsi/harvest_cursor.json` to detect appends, truncation, and log
rotation. Opens `budget_ledger.db` strictly read-only.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from ._io import (
    append_jsonl_locked,
    atomic_write_json,
    read_jsonl_safe,
    sha256_bytes,
    sha256_canonical_json,
    utc_now_iso,
)
from .consult import (
    _is_active_scar,
    _load_skill_entry_from_dir,
    _resolve_skill_manifest_path,
    _safe_load_json,
)
from .events import emit_event

CURSOR_REL = Path("rsi") / "harvest_cursor.json"
SNAPSHOTS_REL = Path("rsi") / "wave_snapshots.jsonl"
SNAPSHOT_MAX_LINE_BYTES = 65536
HASH_WINDOW_BYTES = 256
_GRAVEYARD_INDEX_TAIL_BYTES = 262144


def _emit_rsi_decision_effect(
    *,
    organ_id: str,
    surface: str,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=bool(eff),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None

_TRACKED_JSONL: tuple[tuple[str, Path], ...] = (
    ("routing_events", Path("routing_ledger.jsonl")),
    ("cognitive_traces", Path("cognitive_traces.jsonl")),
    ("smartscript_receipts", Path("smartscripts") / "exec_receipts.jsonl"),
    ("graveyard_events", Path("graveyard.jsonl")),
    ("rsi_events", Path("rsi") / "events.jsonl"),
)


def _read_slice_hash(path: Path, start: int, length: int) -> str:
    if length <= 0:
        return sha256_bytes(b"")
    with path.open("rb") as fh:
        fh.seek(max(0, start))
        data = fh.read(length)
    return sha256_bytes(data)


def _compute_file_fingerprint(path: Path, offset: int) -> dict[str, Any]:
    st = path.stat()
    size = int(st.st_size)
    clamped = max(0, min(int(offset), size))
    head_len = min(HASH_WINDOW_BYTES, clamped)
    tail_len = min(HASH_WINDOW_BYTES, clamped)
    tail_start = clamped - tail_len
    return {
        "inode": int(getattr(st, "st_ino", 0) or 0),
        "byte_offset": clamped,
        "head_sha256": _read_slice_hash(path, 0, head_len),
        "tail_sha256": _read_slice_hash(path, tail_start, tail_len),
    }


def _needs_reset(path: Path, size: int, inode: int, prev: dict[str, Any] | None) -> bool:
    if not isinstance(prev, dict):
        return True
    prev_offset = int(prev.get("byte_offset") or 0)
    if prev_offset <= 0:
        return True
    if size < prev_offset:
        return True
    prev_inode = int(prev.get("inode") or 0)
    if prev_inode != 0 and inode != 0 and prev_inode != inode:
        return True
    head_len = min(HASH_WINDOW_BYTES, prev_offset)
    cur_head = _read_slice_hash(path, 0, head_len)
    if cur_head != str(prev.get("head_sha256") or ""):
        return True
    tail_len = min(HASH_WINDOW_BYTES, prev_offset)
    cur_tail = _read_slice_hash(path, prev_offset - tail_len, tail_len)
    if cur_tail != str(prev.get("tail_sha256") or ""):
        return True
    return False


def _is_cognitive_error(record: dict[str, Any]) -> bool:
    if record.get("error") or record.get("error_type") or record.get("ok") is False:
        return True
    level = str(record.get("level") or record.get("status") or "").strip().lower()
    return level in {"error", "fail", "failed", "exception", "critical"}


def _scan_jsonl_delta(
    path: Path,
    prev: dict[str, Any] | None,
    *,
    count_cognitive_errors: bool = False,
) -> tuple[int, int, dict[str, Any], bool]:
    if not path.is_file():
        return 0, 0, {"inode": 0, "byte_offset": 0, "head_sha256": "", "tail_sha256": ""}, False

    try:
        st = path.stat()
        size = int(st.st_size)
        inode = int(getattr(st, "st_ino", 0) or 0)
    except OSError:
        return 0, 0, dict(prev or {}), False

    reset = _needs_reset(path, size, inode, prev)
    start_offset = 0 if reset else int((prev or {}).get("byte_offset") or 0)

    new_lines = 0
    cog_errors = 0
    end_offset = start_offset

    if size > start_offset:
        try:
            with path.open("rb") as fh:
                fh.seek(start_offset)
                raw = fh.read()
            end_offset = start_offset + len(raw)
            for raw_line in raw.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                new_lines += 1
                if count_cognitive_errors:
                    try:
                        parsed = json.loads(stripped.decode("utf-8", errors="replace"))
                        if isinstance(parsed, dict) and _is_cognitive_error(parsed):
                            cog_errors += 1
                    except (ValueError, TypeError):
                        pass
        except OSError:
            return 0, 0, dict(prev or {}), False
    else:
        end_offset = size

    fp = _compute_file_fingerprint(path, end_offset)
    return new_lines, cog_errors, fp, reset


def _read_budget_db_ro(ops_path: Path) -> dict[str, Any]:
    db_path = ops_path / "budget_ledger.db"
    if not db_path.is_file():
        return {"present": False, "tables": {}}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        table_names = [str(row[0]) for row in cur.fetchall() if row and row[0]]
        preferred = ("reservations", "scope_caps", "window_spend")
        counts: dict[str, int] = {}
        for name in sorted(set(table_names)):
            if name in preferred or name.isidentifier():
                safe_name = name.replace('"', '""')
                try:
                    cur.execute(f'SELECT COUNT(*) FROM "{safe_name}"')
                    row = cur.fetchone()
                    counts[name] = int(row[0]) if row else 0
                except sqlite3.Error:
                    continue
        return {"present": True, "tables": counts}
    except sqlite3.Error:
        return {"present": True, "error": "read_failed", "tables": {}}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _refresh_consult_indexes(ops_path: Path, ts_utc: str) -> None:
    """Fail-open refresh of graveyard and SmartScripts consult indexes when stale."""
    try:
        gy_path = ops_path / "graveyard.jsonl"
        scars_idx = ops_path / "graveyard_scars_index.json"
        if gy_path.is_file():
            stale = (not scars_idx.is_file()) or (
                not isinstance(_safe_load_json(scars_idx), dict)
            )
            if not stale:
                stale = int(scars_idx.stat().st_mtime_ns) < int(gy_path.stat().st_mtime_ns)
            if stale:
                records = read_jsonl_safe(gy_path, tail_bytes=_GRAVEYARD_INDEX_TAIL_BYTES)
                dedup: dict[str, dict[str, Any]] = {}
                order: list[str] = []
                for idx, rec in enumerate(records):
                    rec_id = str(rec.get("id") or rec.get("scar_id") or "").strip()
                    key = rec_id if rec_id else f"gy-{idx}"
                    if key not in dedup:
                        order.append(key)
                    dedup[key] = rec
                active_scars = [dedup[k] for k in order if _is_active_scar(dedup[k])]
                atomic_write_json(
                    scars_idx,
                    {
                        "schema_version": "1.0",
                        "updated_utc": ts_utc,
                        "scars": active_scars,
                    },
                )
    except Exception:
        pass

    try:
        ss_dir = ops_path / "smartscripts"
        cap_idx = ss_dir / "capability_index.json"
        if ss_dir.is_dir():
            skill_dirs = [
                p
                for p in sorted(ss_dir.iterdir(), key=lambda p: p.name)
                if p.is_dir()
                and ((p / "active.json").is_file() or (p / "manifest.json").is_file())
            ]
            if skill_dirs:
                idx_corrupt = cap_idx.is_file() and not isinstance(
                    _safe_load_json(cap_idx), dict
                )
                stale = (not cap_idx.is_file()) or idx_corrupt
                idx_mtime_ns = int(cap_idx.stat().st_mtime_ns) if not stale else None
                if idx_mtime_ns is not None:
                    for sdir in skill_dirs:
                        active_path = sdir / "active.json"
                        active_raw = _safe_load_json(active_path)
                        active_dict = active_raw if isinstance(active_raw, dict) else None
                        manifest_path = _resolve_skill_manifest_path(sdir, active_dict)
                        health_path = sdir / "health.json"
                        for candidate in (active_path, manifest_path, health_path):
                            if (
                                candidate is not None
                                and candidate.is_file()
                                and int(candidate.stat().st_mtime_ns) > idx_mtime_ns
                            ):
                                stale = True
                                break
                        if stale:
                            break
                if stale:
                    skills: list[dict[str, Any]] = []
                    for sdir in skill_dirs:
                        entry = _load_skill_entry_from_dir(sdir)
                        if entry is None:
                            continue
                        item: dict[str, Any] = {
                            "skill_id": entry["skill_id"],
                            "workflow_name": entry["workflow_name"],
                            "active_version": entry["active_version"],
                            "provenance": entry["provenance"],
                            "step_count": entry["step_count"],
                            "health_state": entry["health_state"],
                        }
                        if entry.get("tags"):
                            item["tags"] = entry["tags"]
                        if (
                            entry.get("description")
                            and entry["description"] != entry["workflow_name"]
                        ):
                            item["description"] = entry["description"]
                        if entry.get("script_filename"):
                            item["script_filename"] = entry["script_filename"]
                        if entry.get("command"):
                            item["command"] = entry["command"]
                        skills.append(item)
                    atomic_write_json(
                        cap_idx,
                        {
                            "schema_version": "1.0",
                            "fractalpus_version": "3.0.0",
                            "updated_utc": ts_utc,
                            "skills": skills,
                        },
                    )
    except Exception:
        pass


def load_cursor(ops_dir: Path | str) -> dict[str, Any]:
    """Load persisted harvest cursor from `<ops_dir>/rsi/harvest_cursor.json`."""
    cursor_path = Path(ops_dir) / CURSOR_REL
    if not cursor_path.is_file():
        return {"schema_version": "1.0", "files": {}}
    try:
        data = json.loads(cursor_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            files = data.get("files")
            return {
                "schema_version": str(data.get("schema_version") or "1.0"),
                "updated_utc": data.get("updated_utc"),
                "files": dict(files) if isinstance(files, dict) else {},
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"schema_version": "1.0", "files": {}}


def harvest_wave(
    ops_dir: Path | str,
    *,
    wave_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Harvest delta telemetry across wave ledgers and persist a snapshot."""
    ops_path = Path(ops_dir)
    cursor = load_cursor(ops_path)
    prev_files: dict[str, Any] = cursor.get("files") or {}
    new_files: dict[str, Any] = dict(prev_files)

    deltas: dict[str, int] = {
        "routing_events": 0,
        "cognitive_traces": 0,
        "cognitive_errors": 0,
        "smartscript_receipts": 0,
        "graveyard_events": 0,
        "rsi_events": 0,
        "total_new_lines": 0,
    }
    file_reports: dict[str, Any] = {}

    for metric_key, rel_path in _TRACKED_JSONL:
        rel_str = rel_path.as_posix()
        full_path = ops_path / rel_path
        count_err = metric_key == "cognitive_traces"
        new_lines, cog_errors, fp, was_reset = _scan_jsonl_delta(
            full_path, prev_files.get(rel_str), count_cognitive_errors=count_err
        )
        deltas[metric_key] = new_lines
        deltas["total_new_lines"] += new_lines
        if count_err:
            deltas["cognitive_errors"] = cog_errors
        new_files[rel_str] = fp
        file_reports[rel_str] = {
            "exists": full_path.is_file(),
            "new_lines": new_lines,
            "byte_offset": int(fp.get("byte_offset") or 0),
            "reset": bool(was_reset and bool(prev_files.get(rel_str))),
        }

    budget_db = _read_budget_db_ro(ops_path)
    ts_utc = utc_now_iso()
    snap_digest = sha256_canonical_json(
        {
            "wave_id": wave_id or "",
            "ts_utc": ts_utc,
            "dry_run": bool(dry_run),
            "deltas": deltas,
            "files": file_reports,
        }
    )[:12]
    snapshot: dict[str, Any] = {
        "schema_version": "1.0",
        "snapshot_id": f"snap-{snap_digest}",
        "wave_id": wave_id,
        "ts_utc": ts_utc,
        "dry_run": bool(dry_run),
        "deltas": deltas,
        "budget_db": budget_db,
        "files": file_reports,
    }

    if not dry_run:
        if deltas["total_new_lines"] > 0:
            try:
                emit_event(
                    ops_path,
                    "rsi.wave_harvested",
                    source="rsi.harvest",
                    payload={
                        "snapshot_id": snapshot["snapshot_id"],
                        "wave_id": wave_id,
                        "deltas": deltas,
                    },
                    idempotency_key=f"harvest:{snapshot['snapshot_id']}",
                )
            except Exception:
                pass
            # Advance rsi/events.jsonl cursor past the self-emitted harvest event
            # so a second consecutive harvest on unchanged files sees 0 new lines.
            events_rel = (Path("rsi") / "events.jsonl").as_posix()
            events_path = ops_path / events_rel
            if events_path.is_file():
                try:
                    ev_size = int(events_path.stat().st_size)
                    new_files[events_rel] = _compute_file_fingerprint(events_path, ev_size)
                except OSError:
                    pass

        atomic_write_json(
            ops_path / CURSOR_REL,
            {
                "schema_version": "1.0",
                "updated_utc": ts_utc,
                "files": new_files,
            },
        )
        append_jsonl_locked(
            ops_path / SNAPSHOTS_REL,
            snapshot,
            max_line_bytes=SNAPSHOT_MAX_LINE_BYTES,
            idempotency_key=snapshot["snapshot_id"],
        )
        _refresh_consult_indexes(ops_path, ts_utc)
        _emit_rsi_decision_effect(
            organ_id="fractalpus.rsi.harvest",
            surface="stop",
            event="rsi.harvest.wave_snapshot_harvested",
            consumer_id="fractalpus.rsi.wave_scorecard_consumer",
            activation_mechanism="fractalpus/rsi/harvest.py:harvest_wave",
            before=f"cursor_files={len(prev_files)}",
            after=f"snapshot={snapshot['snapshot_id']}:new_lines={deltas['total_new_lines']}",
            receipt_id=f"harvest:{snapshot['snapshot_id']}",
            effective=bool(deltas["total_new_lines"] > 0),
            dry_run=False,
            ops_dir=ops_path,
            detail={
                "snapshot_id": snapshot["snapshot_id"],
                "wave_id": wave_id,
                "total_new_lines": deltas["total_new_lines"],
                "dry_run": False,
            },
        )

    return snapshot
