"""Trigger B: Delta-watermarked wave telemetry harvester.

Tracks per-file inode, byte offset, head SHA-256, and tail SHA-256 in
`<ops_dir>/rsi/harvest_cursor.json` to detect appends, truncation, and log
rotation. Opens `budget_ledger.db` strictly read-only.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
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
CROSS_SHIFT_SCARS_REL = Path("rsi") / "cross_shift_scars.json"
DEFAULT_SCAR_EXPIRES_AFTER_WAVES = 5
DEFAULT_SCAR_TTL_DAYS = 30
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


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"non_finite_json_constant: {token}")


def _contains_non_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(
            _contains_non_finite_number(k) or _contains_non_finite_number(v)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_contains_non_finite_number(item) for item in value)
    return False


def _needs_reset(path: Path, size: int, inode: int, prev: dict[str, Any] | None) -> bool:
    if not isinstance(prev, dict):
        return True
    raw_offset = prev.get("byte_offset", 0)
    if not _is_strict_int(raw_offset):
        return True
    prev_offset = int(raw_offset)
    if prev_offset <= 0:
        return True
    if size < prev_offset:
        return True
    raw_inode = prev.get("inode", 0)
    if not _is_strict_int(raw_inode) or raw_inode < 0:
        return True
    prev_inode = int(raw_inode)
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
                        parsed = json.loads(
                            stripped.decode("utf-8", errors="replace"),
                            parse_constant=_reject_non_finite_json_constant,
                        )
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
        data = json.loads(
            cursor_path.read_text(encoding="utf-8", errors="replace"),
            parse_constant=_reject_non_finite_json_constant,
        )
        if isinstance(data, dict):
            files = data.get("files")
            clean_files: dict[str, Any] = {}
            if isinstance(files, dict):
                for key, entry in files.items():
                    if isinstance(key, str) and isinstance(entry, dict):
                        clean_files[key] = entry
            return {
                "schema_version": str(data.get("schema_version") or "1.0"),
                "updated_utc": data.get("updated_utc"),
                "files": clean_files,
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"schema_version": "1.0", "files": {}}


def harvest_wave(
    ops_dir: Path | str,
    *,
    wave_id: str | None = None,
    dry_run: bool = False,
    distill_cross_shift: bool = False,
    shift_id: str = "",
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

    if distill_cross_shift:
        snapshot["cross_shift_friction"] = harvest_cross_shift_friction(
            ops_path,
            shift_id=shift_id,
            wave_id=wave_id,
            dry_run=dry_run,
        )

    return snapshot


_VALID_SCAR_SEVERITIES = frozenset({"P0", "P1", "P2"})
_UPGRADE_KEYWORDS = ("upgrade", "migration", "self-upgrade", "self_upgrade", "schema")
_FRICTION_EVENT_KEYWORDS = ("friction", "failure", "fail", "error", "ci", "upgrade")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_affected_paths(record: Mapping[str, Any]) -> list[str]:
    paths: set[str] = set()
    for key in ("affected_paths", "paths", "files"):
        val = record.get(key)
        if isinstance(val, (list, tuple, set)):
            for item in val:
                s = str(item or "").strip()
                if s:
                    paths.add(s)
        elif isinstance(val, str) and val.strip():
            paths.add(val.strip())
    for key in ("file", "path", "target_path"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            paths.add(val.strip())
    return sorted(paths)


def _is_smartscript_failure(record: Mapping[str, Any]) -> bool:
    if record.get("ok") is False or record.get("success") is False:
        return True
    for code_key in ("exit_code", "returncode"):
        code = record.get(code_key)
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            return True
    if record.get("error") or record.get("error_type"):
        return True
    status = str(record.get("status") or "").strip().lower()
    return status in {"error", "fail", "failed", "exception", "timeout", "crashed"}


def _is_upgrade_related(record: Mapping[str, Any]) -> bool:
    parts: list[str] = []
    for key in ("signal_kind", "skill_id", "workflow_name", "command", "title", "symptom", "error", "event"):
        val = record.get(key)
        if val is not None:
            parts.append(str(val))
    tags = record.get("tags")
    if isinstance(tags, (list, tuple, set)):
        parts.extend(str(t) for t in tags)
    haystack = " ".join(parts).lower()
    return any(kw in haystack for kw in _UPGRADE_KEYWORDS)


def _is_friction_rsi_event(record: Mapping[str, Any]) -> bool:
    event_name = str(record.get("event") or record.get("type") or "").strip().lower()
    if any(kw in event_name for kw in _FRICTION_EVENT_KEYWORDS):
        return True
    payload = record.get("payload")
    if isinstance(payload, Mapping):
        payload_text = json.dumps(payload, sort_keys=True, ensure_ascii=False).lower()
        if any(kw in payload_text for kw in _FRICTION_EVENT_KEYWORDS):
            return True
    return False


def _normalize_signal(
    raw: Mapping[str, Any],
    *,
    default_kind: str,
    source_file: str,
    default_shift_id: str,
    default_wave_id: str | None,
    now_iso: str,
) -> dict[str, Any]:
    signal_kind = str(raw.get("signal_kind") or default_kind).strip() or default_kind
    title = ""
    for key in ("title", "summary", "rule", "event", "skill_id", "workflow_name", "error_type"):
        val = str(raw.get(key) or "").strip()
        if val:
            title = val
            break
    if not title:
        title = signal_kind

    symptom = ""
    for key in ("symptom", "error", "message", "reason", "detail", "stderr", "description"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            symptom = val.strip()
            break
    if not symptom:
        payload = raw.get("payload")
        if isinstance(payload, Mapping) and payload:
            symptom = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        else:
            symptom = title

    counterexample = ""
    for key in ("counterexample", "command", "traceback", "stderr"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            counterexample = val.strip()
            break

    affected_paths = _extract_affected_paths(raw)
    raw_sev = str(raw.get("severity") or "P1").strip().upper()
    severity = raw_sev if raw_sev in _VALID_SCAR_SEVERITIES else "P1"

    reason = str(raw.get("reason") or "").strip() or f"Harvested {signal_kind}: {title}"
    verification_condition = (
        str(raw.get("verification_condition") or "").strip()
        or f"Verify {title} no longer reproduces"
    )
    sig_shift = str(raw.get("shift_id") or default_shift_id or "").strip()
    sig_wave_raw = raw.get("wave_id") if raw.get("wave_id") is not None else default_wave_id
    sig_wave = str(sig_wave_raw).strip() if sig_wave_raw is not None and str(sig_wave_raw).strip() else None
    sig_ts = str(raw.get("ts_utc") or raw.get("timestamp") or raw.get("created_at") or now_iso).strip() or now_iso

    digest_input: dict[str, Any] = {
        "source_file": source_file,
        "record": dict(raw),
    }
    if source_file == "extra_signals":
        digest_input["shift_id"] = sig_shift
        digest_input["wave_id"] = sig_wave or ""
    receipt_digest = "sha256:" + sha256_canonical_json(digest_input)

    fp_hex = sha256_canonical_json(
        {
            "signal_kind": signal_kind,
            "title": title,
            "symptom": symptom,
            "affected_paths": sorted(affected_paths),
        }
    )

    return {
        "scar_id": f"xshift-{fp_hex[:16]}",
        "fingerprint": f"sha256:{fp_hex}",
        "signal_kind": signal_kind,
        "severity": severity,
        "title": title,
        "symptom": symptom,
        "counterexample": counterexample,
        "affected_paths": sorted(affected_paths),
        "shift_id": sig_shift,
        "wave_id": sig_wave,
        "ts_utc": sig_ts,
        "reason": reason,
        "verification_condition": verification_condition,
        "receipt": {
            "source_file": source_file,
            "shift_id": sig_shift,
            "wave_id": sig_wave,
            "ts_utc": sig_ts,
            "receipt_digest": receipt_digest,
        },
    }


def _extract_scar_receipt_digests(scar: Mapping[str, Any]) -> set[str]:
    digests: set[str] = set()
    receipts = scar.get("evidence_receipts")
    if isinstance(receipts, list):
        for r in receipts:
            if isinstance(r, Mapping):
                d = str(r.get("receipt_digest") or "").strip()
                if d:
                    digests.add(d)
    return digests


def _load_cross_shift_store_state(
    store_path: Path,
) -> tuple[list[dict[str, Any]], set[str]]:
    raw = _safe_load_json(store_path)
    scars: list[dict[str, Any]] = []
    consumed: set[str] = set()
    if isinstance(raw, dict):
        raw_scars = raw.get("scars")
        if isinstance(raw_scars, list):
            scars = [dict(s) for s in raw_scars if isinstance(s, dict)]
        raw_consumed = raw.get("consumed_evidence_digests")
        if isinstance(raw_consumed, list):
            consumed.update(
                str(d).strip() for d in raw_consumed if str(d or "").strip()
            )
        elif isinstance(raw_consumed, Mapping):
            consumed.update(
                str(k).strip() for k in raw_consumed.keys() if str(k or "").strip()
            )
    elif isinstance(raw, list):
        scars = [dict(s) for s in raw if isinstance(s, dict)]

    for scar in scars:
        consumed.update(_extract_scar_receipt_digests(scar))
    return scars, consumed


def _load_cross_shift_scars_store(store_path: Path) -> list[dict[str, Any]]:
    scars, _ = _load_cross_shift_store_state(store_path)
    return scars


def harvest_cross_shift_friction(
    ops_dir: Path | str,
    *,
    shift_id: str = "",
    wave_id: str | None = None,
    wave_index: int | None = None,
    extra_signals: Sequence[Mapping[str, Any]] | None = None,
    expires_after_waves: int = DEFAULT_SCAR_EXPIRES_AFTER_WAVES,
    ttl_days: int = DEFAULT_SCAR_TTL_DAYS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Harvest and deduplicate cross-shift friction signals into `<ops_dir>/rsi/cross_shift_scars.json`."""
    if not _is_strict_int(expires_after_waves) or expires_after_waves <= 0:
        raise ValueError(
            f"invalid_expires_after_waves: must be a positive int, got {expires_after_waves!r}"
        )
    if not _is_strict_int(ttl_days) or ttl_days <= 0:
        raise ValueError(f"invalid_ttl_days: must be a positive int, got {ttl_days!r}")
    if wave_index is not None and (not _is_strict_int(wave_index) or wave_index < 0):
        raise ValueError(f"invalid_wave_index: must be a non-negative int, got {wave_index!r}")

    ops_path = Path(ops_dir)
    store_path = ops_path / CROSS_SHIFT_SCARS_REL
    now_dt = datetime.now(timezone.utc)
    ts_utc = _format_iso_utc(now_dt)
    expires_at_iso = _format_iso_utc(now_dt + timedelta(days=int(ttl_days)))
    created_wave_idx = int(wave_index) if wave_index is not None else 0

    existing_list, consumed_digests = _load_cross_shift_store_state(store_path)
    scars_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    malformed_count = 0
    malformed_reasons: list[str] = []
    for rec in existing_list:
        sid = str(rec.get("scar_id") or "").strip()
        if not sid:
            malformed_count += 1
            malformed_reasons.append("existing_scar_missing_id")
            continue
        if _contains_non_finite_number(rec):
            malformed_count += 1
            malformed_reasons.append(f"existing_scar_non_finite:{sid}")
            continue
        if sid not in scars_by_id:
            order.append(sid)
        scars_by_id[sid] = rec

    raw_signals: list[tuple[str, str, Mapping[str, Any]]] = []

    # 1. cognitive_traces.jsonl -> runtime_error
    cog_path = ops_path / "cognitive_traces.jsonl"
    for rec in read_jsonl_safe(cog_path):
        if _is_cognitive_error(rec):
            raw_signals.append(("cognitive_traces.jsonl", "runtime_error", rec))

    # 2. smartscripts/exec_receipts.jsonl -> upgrade_friction or smartscript_failure
    ss_path = ops_path / "smartscripts" / "exec_receipts.jsonl"
    for rec in read_jsonl_safe(ss_path):
        if _is_smartscript_failure(rec):
            kind = "upgrade_friction" if _is_upgrade_related(rec) else "smartscript_failure"
            raw_signals.append(("smartscripts/exec_receipts.jsonl", kind, rec))

    # 3. graveyard.jsonl -> graveyard_scar
    gy_path = ops_path / "graveyard.jsonl"
    for rec in read_jsonl_safe(gy_path):
        if _is_active_scar(rec):
            raw_signals.append(("graveyard.jsonl", "graveyard_scar", rec))

    # 4. rsi/events.jsonl -> friction/failure/ci/upgrade events
    ev_path = ops_path / "rsi" / "events.jsonl"
    for rec in read_jsonl_safe(ev_path):
        if _is_friction_rsi_event(rec):
            ev_text = json.dumps(rec, sort_keys=True, ensure_ascii=False).lower()
            if "upgrade" in ev_text:
                kind = "upgrade_friction"
            elif "ci" in ev_text:
                kind = "ci_friction"
            else:
                kind = "rsi_friction"
            raw_signals.append(("rsi/events.jsonl", kind, rec))

    # 5. optional ci_friction.jsonl and upgrade_friction.jsonl
    ci_path = ops_path / "ci_friction.jsonl"
    if ci_path.is_file():
        for rec in read_jsonl_safe(ci_path):
            raw_signals.append(("ci_friction.jsonl", "ci_friction", rec))

    upg_path = ops_path / "upgrade_friction.jsonl"
    if upg_path.is_file():
        for rec in read_jsonl_safe(upg_path):
            raw_signals.append(("upgrade_friction.jsonl", "upgrade_friction", rec))

    # 6. extra_signals
    if extra_signals is not None:
        if isinstance(extra_signals, (str, bytes, Mapping)):
            raise ValueError("invalid_extra_signals: must be a sequence of mappings")
        for idx, sig in enumerate(extra_signals):
            if not isinstance(sig, Mapping):
                raise ValueError(
                    f"invalid_extra_signal[{idx}]: must be a mapping, got {type(sig).__name__}"
                )
            if _contains_non_finite_number(sig):
                raise ValueError(
                    f"invalid_extra_signal[{idx}]: contains non-finite numeric value"
                )
            raw_signals.append(("extra_signals", "external_friction", sig))

    new_signals_count = 0
    deduped_count = 0

    for source_file, default_kind, raw_rec in raw_signals:
        if _contains_non_finite_number(raw_rec):
            malformed_count += 1
            malformed_reasons.append(f"signal_non_finite:{source_file}")
            continue
        norm = _normalize_signal(
            raw_rec,
            default_kind=default_kind,
            source_file=source_file,
            default_shift_id=shift_id,
            default_wave_id=wave_id,
            now_iso=ts_utc,
        )
        sid = norm["scar_id"]
        receipt = norm["receipt"]
        receipt_digest = receipt["receipt_digest"]

        if receipt_digest in consumed_digests:
            deduped_count += 1
            continue

        consumed_digests.add(receipt_digest)

        if sid not in scars_by_id:
            source_shifts = sorted({norm["shift_id"]}) if norm["shift_id"] else []
            source_waves = sorted({norm["wave_id"]}) if norm["wave_id"] else []
            scars_by_id[sid] = {
                "scar_id": sid,
                "fingerprint": norm["fingerprint"],
                "signal_kind": norm["signal_kind"],
                "severity": norm["severity"],
                "title": norm["title"],
                "symptom": norm["symptom"],
                "counterexample": norm["counterexample"],
                "affected_paths": norm["affected_paths"],
                "source_shifts": source_shifts,
                "source_waves": source_waves,
                "occurrence_count": 1,
                "first_seen_utc": norm["ts_utc"],
                "last_seen_utc": norm["ts_utc"],
                "evidence_receipts": [receipt],
                "reason": norm["reason"],
                "expires_after_waves": int(expires_after_waves),
                "created_wave_index": created_wave_idx,
                "expires_at_utc": expires_at_iso,
                "verification_condition": norm["verification_condition"],
                "superseded_by": None,
                "status": "active",
            }
            order.append(sid)
            new_signals_count += 1
        else:
            existing = scars_by_id[sid]
            existing_receipts = existing.get("evidence_receipts")
            if not isinstance(existing_receipts, list):
                existing_receipts = []
                existing["evidence_receipts"] = existing_receipts
            seen_digests = {
                str(r.get("receipt_digest") or "")
                for r in existing_receipts
                if isinstance(r, Mapping)
            }
            deduped_count += 1
            if receipt_digest in seen_digests:
                continue

            existing_receipts.append(receipt)
            existing["occurrence_count"] = int(existing.get("occurrence_count") or 0) + 1
            existing["last_seen_utc"] = max(
                str(existing.get("last_seen_utc") or ""),
                norm["ts_utc"],
            ) or norm["ts_utc"]

            shifts = {str(s) for s in (existing.get("source_shifts") or []) if str(s).strip()}
            if norm["shift_id"]:
                shifts.add(norm["shift_id"])
            existing["source_shifts"] = sorted(shifts)

            waves = {str(w) for w in (existing.get("source_waves") or []) if str(w).strip()}
            if norm["wave_id"]:
                waves.add(norm["wave_id"])
            existing["source_waves"] = sorted(waves)

    active_scars = [scars_by_id[sid] for sid in order if sid in scars_by_id]

    if not dry_run:
        atomic_write_json(
            store_path,
            {
                "schema_version": "1.0",
                "updated_utc": ts_utc,
                "scars": active_scars,
                "consumed_evidence_digests": sorted(consumed_digests),
            },
            ops_dir=ops_path,
        )

    return {
        "schema_version": "1.0",
        "shift_id": shift_id,
        "wave_id": wave_id,
        "harvested_utc": ts_utc,
        "dry_run": bool(dry_run),
        "new_signals_count": new_signals_count,
        "deduped_count": deduped_count,
        "malformed_count": malformed_count,
        "malformed_reasons": malformed_reasons,
        "active_scars_count": len(active_scars),
        "consumed_evidence_digests_count": len(consumed_digests),
        "scars": active_scars,
        "store_path": str(store_path),
    }


def prune_expired_harvested_scars(
    ops_dir: Path | str,
    *,
    current_wave_index: int | None = None,
    now_utc: datetime | None = None,
    superseded_map: Mapping[str, str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune expired, superseded, or malformed scars from `<ops_dir>/rsi/cross_shift_scars.json`."""
    if current_wave_index is not None and (
        not _is_strict_int(current_wave_index) or current_wave_index < 0
    ):
        raise ValueError(
            f"invalid_current_wave_index: must be a non-negative int, got {current_wave_index!r}"
        )
    ops_path = Path(ops_dir)
    store_path = ops_path / CROSS_SHIFT_SCARS_REL
    now_dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_dt.astimezone(timezone.utc)
    ts_utc = _format_iso_utc(now_dt)

    existing_scars, consumed_digests = _load_cross_shift_store_state(store_path)
    before_count = len(existing_scars)

    kept: list[dict[str, Any]] = []
    pruned_records: list[dict[str, Any]] = []

    for scar in existing_scars:
        consumed_digests.update(_extract_scar_receipt_digests(scar))
        scar_id = str(scar.get("scar_id") or "").strip()
        reason = str(scar.get("reason") or "").strip()
        expires_after = scar.get("expires_after_waves")
        expires_at_raw = scar.get("expires_at_utc")
        status = str(scar.get("status") or "active").strip().lower()
        superseded_by = (
            superseded_map.get(scar_id)
            if isinstance(superseded_map, Mapping) and scar_id in superseded_map
            else scar.get("superseded_by")
        )

        prune_reason: str | None = None

        # (a) missing non-empty reason or missing both expires_after_waves and expires_at_utc
        if _contains_non_finite_number(scar):
            prune_reason = "non_finite_numeric_field"
        elif not scar_id:
            prune_reason = "missing_scar_id"
        elif not reason or (expires_after is None and not str(expires_at_raw or "").strip()):
            prune_reason = "missing_reason_or_expiry"
        # (d) superseded or already marked pruned/superseded
        elif superseded_by or status in ("pruned", "superseded"):
            prune_reason = "superseded" if (superseded_by or status == "superseded") else "status_pruned"
        else:
            # (b) expires_at_utc <= now_utc
            exp_dt = _parse_iso_utc(expires_at_raw)
            if exp_dt is not None and exp_dt <= now_dt:
                prune_reason = "expired_ttl"
            # (c) wave expiry
            elif current_wave_index is not None and expires_after is not None:
                if not _is_strict_int(current_wave_index) or current_wave_index < 0:
                    raise ValueError(
                        f"invalid_current_wave_index: must be a non-negative int, got {current_wave_index!r}"
                    )
                if not _is_strict_int(expires_after) or expires_after <= 0:
                    prune_reason = "invalid_wave_expiry"
                else:
                    raw_created_idx = scar.get("created_wave_index", 0)
                    if not _is_strict_int(raw_created_idx) or raw_created_idx < 0:
                        prune_reason = "invalid_wave_expiry"
                    elif int(current_wave_index) - int(raw_created_idx) >= int(expires_after):
                        prune_reason = "expired_waves"

        if prune_reason is not None:
            pruned_records.append(
                {
                    "scar_id": scar_id,
                    "reason": reason,
                    "prune_reason": prune_reason,
                    "superseded_by": superseded_by,
                }
            )
        else:
            kept.append(scar)

    if not dry_run and store_path.is_file():
        atomic_write_json(
            store_path,
            {
                "schema_version": "1.0",
                "updated_utc": ts_utc,
                "scars": kept,
                "consumed_evidence_digests": sorted(consumed_digests),
            },
            ops_dir=ops_path,
        )

    return {
        "schema_version": "1.0",
        "pruned_at_utc": ts_utc,
        "before_count": before_count,
        "after_count": len(kept),
        "pruned_count": len(pruned_records),
        "consumed_evidence_digests_count": len(consumed_digests),
        "pruned_ids": [r["scar_id"] for r in pruned_records],
        "pruned_records": pruned_records,
        "dry_run": bool(dry_run),
        "store_path": str(store_path),
    }
