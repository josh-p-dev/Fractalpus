"""Graveyard lifecycle transitions, schema migration, compaction, and cross-organ promotion.

Pure-stdlib Python 3.10+ module extracted from `scripts/graveyard_graph.py`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import pathlib
import re
import secrets
from typing import Any, Callable, Sequence

from .file_lock import (
    GRAVEYARD_SCHEMA_VERSION,
    MAX_ANTIBODY_ADVICE_CHARS,
    SEVERITY_WEIGHTS,
    VALID_GRAVEYARD_SOURCES,
    VALID_SEVERITIES,
    _GRAVEYARD_APPEND_LOCK,
    _append_jsonl_line_unlocked,
    _atomic_write_bytes,
    _atomic_write_text,
    _globs_may_overlap,
    _graveyard_file_lock,
    _graveyard_lock_path,
    _has_graveyard_receipt,
    _is_nonempty_str,
    _parse_iso_utc,
    _stamp_now,
    _truncate_text,
    _utc_now_iso,
    config_loader,
)
from .scar_store import (
    _extract_scar_id,
    _infer_antibody_state,
    _load_graveyard_records,
    _materialize_graveyard_scars,
    _normalize_trigger_matcher,
    _record_graveyard_scar_unlocked,
    compute_scar_fingerprint,
    derive_scar_id,
    resolve_graveyard_index_path,
    resolve_graveyard_path,
)


def _migrate_1_0_to_2_0(rec: dict[str, Any]) -> dict[str, Any]:
    """Losslessly upgrade a v1.0 graveyard record (scar or event) to v2.0, preserving unknown fields."""
    out = dict(rec)
    event = str(out.get("event") or "").strip().lower()
    if event in ("hit", "prevented", "harden", "supersede", "quarantine", "expire"):
        out["schema_version"] = "2.0"
        return out

    scar_id = _extract_scar_id(out)
    symptom = str(out.get("symptom_pattern") or out.get("summary") or out.get("title") or "").strip()
    advice = _truncate_text(
        str(out.get("antibody_advice") or out.get("do_instead") or ""),
        MAX_ANTIBODY_ADVICE_CHARS,
    )
    raw_globs = out.get("owned_globs") if isinstance(out.get("owned_globs"), list) else []
    raw_tags = out.get("tags") if isinstance(out.get("tags"), list) else []
    existing_tm = out.get("trigger_matcher") if isinstance(out.get("trigger_matcher"), dict) else None
    tm = _normalize_trigger_matcher(
        existing_tm,
        fallback_globs=[g for g in raw_globs if isinstance(g, str)],
        fallback_symbols=[t for t in raw_tags if isinstance(t, str)],
    )
    source = str(out.get("source") or "manual").strip().lower()
    if source not in VALID_GRAVEYARD_SOURCES:
        source = "manual"
    severity = str(out.get("severity") or "P1").strip().upper()
    if severity not in VALID_SEVERITIES:
        severity = "P1"

    fp = str(out.get("fingerprint") or "").strip()
    if not fp:
        fp = compute_scar_fingerprint(source, symptom, tm["file_globs"], tm["tools"], tm["symbols"])

    if not scar_id:
        scar_id = derive_scar_id(fp)

    valid_to = out.get("valid_to")
    if valid_to is None:
        valid_to = out.get("invalid_at") or out.get("expires_utc") or None

    now_dt = datetime.now(timezone.utc)
    state = _infer_antibody_state(out, now_dt=now_dt)

    out["schema_version"] = "2.0"
    out["scar_id"] = scar_id
    out["id"] = scar_id
    out["fingerprint"] = fp
    out["source"] = source
    out["antibody_state"] = state
    out["severity"] = severity
    out["symptom_pattern"] = symptom
    out["summary"] = symptom
    out["trigger_matcher"] = tm
    out["owned_globs"] = list(tm["file_globs"])
    out["antibody_advice"] = advice
    if advice:
        out["do_instead"] = advice
    out.setdefault("repro_test_path", None)
    out.setdefault("valid_from", out.get("created_utc") or _utc_now_iso())
    out["valid_to"] = valid_to
    if valid_to is not None and out.get("expires_utc") is None:
        out["expires_utc"] = valid_to
    out.setdefault("superseded_by", None)
    out.setdefault("expiry_condition", "")
    out.setdefault("reason", "")
    out.setdefault("hit_count", 1)
    out.setdefault("prevented_count", 0)
    out.setdefault("override_count", 0)
    out.setdefault("firing_count", 0)
    out.setdefault("last_seen_utc", out.get("created_utc") or _utc_now_iso())
    out.setdefault("trust_tier", "unverified_note")
    out.setdefault("receipt_verified", bool(out.get("trust_tier") == "receipt_verified" and _has_graveyard_receipt(out)))
    out.setdefault("falsifying_receipt", "")
    out.setdefault("target_ast_hash", "")
    out.setdefault("e_value", 1.0)
    out.setdefault("quarantined", False)
    out.setdefault("mast_code", "")
    out.setdefault("repo_scope", "")
    out.setdefault("status", "quarantined" if out.get("quarantined") is True else state)
    out.setdefault("tags", list(raw_tags))
    return out


MIGRATORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "1.0->2.0": _migrate_1_0_to_2_0,
}


def _append_lifecycle_event_unlocked(
    gy_path: pathlib.Path,
    *,
    event_kind: str,
    target_id: str,
    prefix: str,
    fields: dict[str, Any] | None = None,
    require_exists: bool = True,
) -> dict[str, Any]:
    clean_id = str(target_id or "").strip()
    if not clean_id:
        raise ValueError(f"Event {event_kind!r} target `scar_id` must be a non-empty string.")
    if require_exists:
        existing_ids = {_extract_scar_id(s) for s in _materialize_graveyard_scars(gy_path)}
        if clean_id not in existing_ids:
            raise ValueError(f"Graveyard scar {clean_id!r} not found in {gy_path}.")
    created_ns, created_seq, ts_compact, created_utc = _stamp_now()
    event: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "event": event_kind,
        "id": f"{prefix}-{ts_compact}-{secrets.token_hex(4)}",
        "target_id": clean_id,
        "timestamp_utc": created_utc,
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    if fields:
        event.update(fields)
    _append_jsonl_line_unlocked(gy_path, event)
    return event


def record_scar_hit(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    reason: str = "",
    last_seen_utc: str = "",
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a `hit` event incrementing `hit_count` and updating `last_seen_utc`."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    fields: dict[str, Any] = {"last_seen_utc": str(last_seen_utc or "").strip() or _utc_now_iso()}
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path, event_kind="hit", target_id=scar_id, prefix="hit", fields=fields
            )


def record_scar_prevented(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    override: bool = False,
    reason: str = "",
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a `prevented` event incrementing `prevented_count`/`firing_count` (and `override_count` if overridden)."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    fields: dict[str, Any] = {
        "override": bool(override),
        "last_seen_utc": _utc_now_iso(),
    }
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path, event_kind="prevented", target_id=scar_id, prefix="prev", fields=fields
            )


def quarantine_graveyard_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    reason: str,
    e_value: float | None = None,
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a quarantine event for an existing graveyard scar (never rewrites prior lines)."""
    clean_id = str(scar_id or "").strip()
    clean_reason = str(reason or "").strip()
    if not clean_id:
        raise ValueError("Quarantined scar id (`scar_id`) must be a non-empty string.")
    if not clean_reason:
        raise ValueError("Quarantine `reason` must be a non-empty string.")

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="quarantine",
                target_id=clean_id,
                prefix="quar",
                fields={
                    "reason": clean_reason,
                    "e_value": float(e_value) if e_value is not None else None,
                    "quarantined_utc": _utc_now_iso(),
                },
            )


def supersede_graveyard_scar(
    repo_root: str | pathlib.Path,
    *,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    reason: str = "",
    graveyard_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Append a bi-temporal supersession event to `.ops/graveyard.jsonl` (never rewrites prior lines)."""
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded scar id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty scar id string.")
    if clean_old == clean_new:
        raise ValueError(f"Graveyard scar {clean_old!r} cannot supersede itself.")

    raw_ia = str(invalid_at or "").strip()
    if raw_ia and _parse_iso_utc(raw_ia) is None:
        raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    fields: dict[str, Any] = {
        "superseded_by": clean_new,
        "invalid_at": raw_ia or _utc_now_iso(),
    }
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()

    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="supersede",
                target_id=clean_old,
                prefix="sup",
                fields=fields,
            )


def expire_graveyard_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    expiry_condition: str = "manual_expiry",
    reason: str = "",
    valid_to: str = "",
    graveyard_path: pathlib.Path | str | None = None,
    index_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append an `expire` event and rebuild the active index atomically."""
    from .index_compiler import _compile_graveyard_index_unlocked

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    fields: dict[str, Any] = {
        "expiry_condition": str(expiry_condition or "manual_expiry").strip(),
        "valid_to": str(valid_to or "").strip() or _utc_now_iso(),
    }
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            ev = _append_lifecycle_event_unlocked(
                gy_path, event_kind="expire", target_id=scar_id, prefix="exp", fields=fields
            )
            _compile_graveyard_index_unlocked(gy_path, idx_path)
            return ev


def harden_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    repro_test_path: str,
    *,
    graveyard_path: pathlib.Path | str | None = None,
    index_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Mark a scar as `hardened_by_test` and immediately rebuild index to remove prompt warning."""
    from .index_compiler import _compile_graveyard_index_unlocked

    clean_repro = str(repro_test_path or "").strip()
    if not clean_repro:
        raise ValueError("`repro_test_path` must be a non-empty path string.")
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            ev = _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="harden",
                target_id=scar_id,
                prefix="hard",
                fields={"repro_test_path": clean_repro},
            )
            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)
            ev["index_active_count"] = idx["active_count"]
            return ev


def _trace_matches_scar(scar_record: dict[str, Any], trace: Any) -> bool:
    tm = scar_record.get("trigger_matcher") if isinstance(scar_record.get("trigger_matcher"), dict) else {}
    tools = [str(t).strip().lower() for t in (tm.get("tools") or ()) if str(t).strip()]
    globs = [str(g).strip() for g in (tm.get("file_globs") or scar_record.get("owned_globs") or ()) if str(g).strip()]
    cmd_regex = str(tm.get("command_regex") or "").strip()
    symbols = [str(s).strip().lower() for s in (tm.get("symbols") or ()) if str(s).strip()]

    if not tools and not globs and not cmd_regex and not symbols:
        return False

    if isinstance(trace, dict):
        t_tool = str(trace.get("tool_name") or trace.get("tool") or "").strip().lower()
        t_cmd = str(trace.get("command_skeleton") or trace.get("command") or trace.get("cmd") or "")
        t_path = str(trace.get("target_path_rel") or trace.get("path") or trace.get("file") or "")
        t_text = json.dumps(trace, ensure_ascii=False).lower()
    else:
        t_tool = ""
        t_cmd = str(trace or "")
        t_path = ""
        t_text = t_cmd.lower()

    if tools and t_tool and t_tool not in tools:
        return False
    if cmd_regex:
        try:
            if not re.search(cmd_regex, t_cmd or t_text, re.IGNORECASE):
                return False
        except re.error:
            if cmd_regex.lower() not in (t_cmd or t_text).lower():
                return False
        return True
    if globs and t_path:
        norm_p = t_path.replace("\\", "/").lower()
        for g in globs:
            try:
                if _globs_may_overlap(g, norm_p):
                    return True
            except ValueError:
                if g.lower() in norm_p:
                    return True
    if symbols:
        if any(sym in t_text for sym in symbols):
            return True
    return False


def check_self_corpus_tolerance(
    scar_record: dict[str, Any],
    clean_traces: Sequence[Any],
    *,
    max_alpha_fp: float = 0.01,
) -> dict[str, Any]:
    """Evaluate false-positive rate of a candidate scar against clean traces."""
    traces = list(clean_traces or ())
    total = len(traces)
    matched_indices: list[int] = []
    for idx, trace in enumerate(traces):
        if _trace_matches_scar(scar_record, trace):
            matched_indices.append(idx)
    fp_count = len(matched_indices)
    alpha_fp = (fp_count / total) if total > 0 else 0.0
    accepted = alpha_fp <= float(max_alpha_fp)
    return {
        "accepted": accepted,
        "fp_count": fp_count,
        "total_traces": total,
        "alpha_fp": alpha_fp,
        "max_alpha_fp": float(max_alpha_fp),
        "matched_trace_indices": matched_indices,
    }


def compact_graveyard(
    repo_root: str | pathlib.Path,
    *,
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
    archive_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Fold append-only events into a compact snapshot, archiving the prior JSONL."""
    from .index_compiler import _compile_graveyard_index_unlocked

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            raw_records = _load_graveyard_records(gy_path)
            materialized = _materialize_graveyard_scars(gy_path)
            archive_path_str = ""
            if gy_path.is_file() and raw_records:
                arch_dir = pathlib.Path(archive_dir).resolve() if archive_dir else gy_path.parent
                arch_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
                arch_path = arch_dir / f"graveyard.archive.{stamp}.jsonl"
                _atomic_write_bytes(arch_path, gy_path.read_bytes())
                archive_path_str = str(arch_path)
            lines = [json.dumps(s, ensure_ascii=False, separators=(",", ":")) for s in materialized]
            _atomic_write_text(gy_path, ("\n".join(lines) + "\n") if lines else "")
            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)
            return {
                "before_lines": len(raw_records),
                "after_lines": len(materialized),
                "archive_path": archive_path_str,
                "active_count": idx["active_count"],
                "graveyard_path": str(gy_path),
                "index_path": str(idx_path),
            }


def migrate_graveyard(
    repo_root: str | pathlib.Path,
    *,
    to_version: str = "2.0",
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Losslessly migrate `.ops/graveyard.jsonl` records via `MIGRATORS` and rebuild the index."""
    from .index_compiler import _compile_graveyard_index_unlocked

    target_ver = str(to_version or "2.0").strip()
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            raw_records = _load_graveyard_records(gy_path)
            migrated: list[dict[str, Any]] = []
            migrated_count = 0
            already_current = 0
            for rec in raw_records:
                cur_ver = str(rec.get("schema_version") or "1.0").strip()
                if cur_ver == target_ver:
                    migrated.append(rec)
                    already_current += 1
                    continue
                edge = f"{cur_ver}->{target_ver}"
                fn = MIGRATORS.get(edge)
                if fn is None:
                    raise ValueError(f"Unsupported graveyard migration path: {edge!r}")
                migrated.append(fn(rec))
                migrated_count += 1
            lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in migrated]
            _atomic_write_text(gy_path, ("\n".join(lines) + "\n") if lines else "")
            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)
            return {
                "schema_version": target_ver,
                "migrated_count": migrated_count,
                "already_current_count": already_current,
                "total_records": len(migrated),
                "active_count": idx["active_count"],
                "graveyard_path": str(gy_path),
                "index_path": str(idx_path),
            }


def _read_jsonl_safe(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except (json.JSONDecodeError, ValueError):
            continue
    return out


def _emit_promotion_decision_effect(
    *,
    promoted_count: int,
    deduped_count: int,
    total_candidates: int,
    skipped_below_threshold: int,
    rejected_count: int,
    ops_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Attribute honest consolidation yield to the capability/organ ledger."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
    organ_id = "fractalpus.graveyard_cells.promotion"
    consumer_id = "fractalpus.graveyard_cells.index_compiler"
    surface = "stop_consolidate"
    event = "graveyard.promotion.completed"
    activation_mechanism = f"{surface}:{event}"
    yield_count = int(promoted_count) + int(deduped_count)
    effective = yield_count > 0
    receipt_material = json.dumps(
        {
            "promoted": int(promoted_count),
            "deduped": int(deduped_count),
            "total": int(total_candidates),
            "skipped": int(skipped_below_threshold),
            "rejected": int(rejected_count),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    receipt_id = hashlib.sha256(receipt_material).hexdigest()[:16]
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": f"candidates:{int(total_candidates)}",
            "after": f"promoted:{int(promoted_count)},deduped:{int(deduped_count)}",
            "receipt_id": receipt_id,
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=activation_mechanism,
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "surface": surface,
                "event": event,
                "promoted_count": int(promoted_count),
                "deduped_count": int(deduped_count),
                "yield_count": yield_count,
                "total_candidates": int(total_candidates),
                "skipped_below_threshold": int(skipped_below_threshold),
                "rejected_count": int(rejected_count),
            },
            ops_dir=eff_ops,
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def promote_candidates(
    repo_root: str | pathlib.Path,
    *,
    min_recurrence: int = 2,
    use_jev: bool = False,
    clean_traces: Sequence[Any] | None = None,
    max_alpha_fp: float = 0.01,
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
    candidates_path: str | pathlib.Path | None = None,
    events_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Promote recurring friction candidates and `smartscript.deopt_bailout` events to active scars."""
    from .index_compiler import _compile_graveyard_index_unlocked

    root = pathlib.Path(repo_root).resolve()
    gy_path = resolve_graveyard_path(root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(root, index_path=index_path)
    ops_root = config_loader.resolve_ops_root(root)
    cand_path = (
        pathlib.Path(candidates_path).resolve()
        if candidates_path is not None
        else ops_root / "runtime" / "friction_candidates.jsonl"
    )
    ev_path = (
        pathlib.Path(events_path).resolve()
        if events_path is not None
        else ops_root / "rsi" / "events.jsonl"
    )

    jev_used = False
    if use_jev:
        # Fail closed to deterministic logic when Jev is unavailable (zero Claude/Codex API calls).
        jev_used = False

    grouped: dict[str, dict[str, Any]] = {}

    # 1. Read friction_candidates.jsonl
    for rec in _read_jsonl_safe(cand_path):
        source = str(rec.get("source") or "tool_failure").strip().lower()
        if source not in VALID_GRAVEYARD_SOURCES:
            source = "tool_failure"
        symptom = str(
            rec.get("symptom_pattern")
            or rec.get("error_message_redacted")
            or rec.get("error_type")
            or rec.get("signature")
            or rec.get("summary")
            or ""
        ).strip()
        if not symptom:
            continue
        tool = str(rec.get("tool_name") or rec.get("tool") or "").strip()
        tools = [tool] if tool else (list(rec.get("tools") or []) if isinstance(rec.get("tools"), list) else [])
        raw_globs = rec.get("file_globs") or rec.get("owned_globs") or []
        if not raw_globs and _is_nonempty_str(rec.get("target_path_rel")):
            raw_globs = [str(rec["target_path_rel"]).strip()]
        globs = [g for g in raw_globs if isinstance(g, str) and g.strip()] if isinstance(raw_globs, list) else []
        symbols = [s for s in (rec.get("symbols") or []) if isinstance(s, str) and s.strip()]
        if _is_nonempty_str(rec.get("error_type")):
            symbols.append(str(rec["error_type"]).strip())
        fp = str(rec.get("fingerprint") or "").strip() or compute_scar_fingerprint(
            source, symptom, globs, tools, symbols
        )
        severity = str(rec.get("severity") or ("P1" if rec.get("hook_decision") == "deny" else "P2")).strip().upper()
        if severity not in VALID_SEVERITIES:
            severity = "P2"
        receipt = rec.get("falsifying_receipt") or f"friction_candidate:{fp[:19]}"
        advice = str(rec.get("antibody_advice") or rec.get("do_instead") or f"Avoid repeating: {symptom}").strip()
        cmd_regex = str(rec.get("command_regex") or "").strip()
        bucket = grouped.get(fp)
        if bucket is None:
            grouped[fp] = {
                "fingerprint": fp,
                "source": source,
                "severity": severity,
                "symptom_pattern": symptom,
                "tools": list(tools),
                "file_globs": list(globs),
                "symbols": list(symbols),
                "command_regex": cmd_regex,
                "antibody_advice": _truncate_text(advice, MAX_ANTIBODY_ADVICE_CHARS),
                "falsifying_receipt": receipt,
                "recurrence": int(rec.get("recurrence") or 1),
                "mast_code": str(rec.get("mast_code") or "").strip(),
            }
        else:
            bucket["recurrence"] += int(rec.get("recurrence") or 1)
            if SEVERITY_WEIGHTS.get(severity, 0) > SEVERITY_WEIGHTS.get(bucket["severity"], 0):
                bucket["severity"] = severity

    # 2. Read .ops/rsi/events.jsonl for smartscript.deopt_bailout
    for rec in _read_jsonl_safe(ev_path):
        if str(rec.get("event") or "").strip() != "smartscript.deopt_bailout":
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        skill_id = str(payload.get("skill_id") or rec.get("skill_id") or "unknown-skill").strip()
        deopt_code = str(payload.get("deopt_code") or rec.get("deopt_code") or "DEOPT_BAILOUT").strip()
        failed_assertion = str(payload.get("failed_assertion") or rec.get("failed_assertion") or "").strip()
        stderr_excerpt = str(payload.get("stderr_excerpt") or rec.get("stderr_excerpt") or "").strip()
        receipt = (
            payload.get("falsifying_receipt")
            or rec.get("falsifying_receipt")
            or f"deopt://{skill_id}/{deopt_code}"
        )
        symptom_parts = [f"SmartScript {skill_id} deopt ({deopt_code})"]
        if failed_assertion:
            symptom_parts.append(failed_assertion)
        elif stderr_excerpt:
            symptom_parts.append(_truncate_text(stderr_excerpt, 120))
        symptom = ": ".join(symptom_parts)
        symbols = [skill_id, deopt_code]
        tools = ["run_command"]
        globs: list[str] = [f".ops/smartscripts/{skill_id}/**"]
        fp = compute_scar_fingerprint("deopt_bailout", symptom, globs, tools, symbols)
        advice = _truncate_text(
            f"Verify inputs/postconditions for SmartScript {skill_id} before running; fall back to System-2.",
            MAX_ANTIBODY_ADVICE_CHARS,
        )
        bucket = grouped.get(fp)
        if bucket is None:
            grouped[fp] = {
                "fingerprint": fp,
                "source": "deopt_bailout",
                "severity": "P1",
                "symptom_pattern": symptom,
                "tools": tools,
                "file_globs": globs,
                "symbols": symbols,
                "command_regex": "",
                "antibody_advice": advice,
                "falsifying_receipt": receipt,
                "recurrence": 1,
                "mast_code": "MAST-SS-DEOPT",
            }
        else:
            bucket["recurrence"] += 1

    promoted_ids: list[str] = []
    hit_ids: list[str] = []
    rejected_by_tolerance: list[dict[str, Any]] = []
    skipped_below_threshold = 0

    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            existing = _materialize_graveyard_scars(gy_path)
            existing_by_fp: dict[str, str] = {}
            for s in existing:
                sfp = str(s.get("fingerprint") or "").strip()
                if sfp:
                    existing_by_fp[sfp] = _extract_scar_id(s)

            for fp, cand in grouped.items():
                if fp in existing_by_fp:
                    sid = existing_by_fp[fp]
                    _append_lifecycle_event_unlocked(
                        gy_path,
                        event_kind="hit",
                        target_id=sid,
                        prefix="hit",
                        fields={"last_seen_utc": _utc_now_iso(), "reason": "candidate_recurrence"},
                        require_exists=False,
                    )
                    hit_ids.append(sid)
                    continue

                is_deopt = cand["source"] == "deopt_bailout"
                is_high_sev = cand["severity"] in ("P0", "P1")
                eff_threshold = 1 if is_deopt else int(min_recurrence)
                if cand["recurrence"] < eff_threshold and not is_high_sev:
                    skipped_below_threshold += 1
                    continue

                tm = {
                    "tools": cand["tools"],
                    "command_regex": cand["command_regex"],
                    "file_globs": cand["file_globs"],
                    "symbols": cand["symbols"],
                }
                if clean_traces is not None:
                    tol = check_self_corpus_tolerance(
                        {"trigger_matcher": tm},
                        clean_traces,
                        max_alpha_fp=max_alpha_fp,
                    )
                    if not tol["accepted"]:
                        rejected_by_tolerance.append({"fingerprint": fp, **tol})
                        continue

                new_scar = _record_graveyard_scar_unlocked(
                    gy_path,
                    summary=cand["symptom_pattern"],
                    symptom_pattern=cand["symptom_pattern"],
                    source=cand["source"],
                    severity=cand["severity"],
                    antibody_state="active",
                    antibody_advice=cand["antibody_advice"],
                    trigger_matcher=tm,
                    owned_globs=cand["file_globs"],
                    tags=cand["symbols"],
                    trust_tier="receipt_verified",
                    falsifying_receipt=cand["falsifying_receipt"],
                    hit_count=cand["recurrence"],
                    mast_code=cand["mast_code"],
                    fingerprint=fp,
                )
                promoted_ids.append(new_scar["scar_id"])
                existing_by_fp[fp] = new_scar["scar_id"]

            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)

    promoted_count = len(promoted_ids)
    deduped_count = len(hit_ids)
    total_candidates = len(grouped)
    yield_count = promoted_count + deduped_count
    effective = yield_count > 0
    yield_rate = round(yield_count / total_candidates, 4) if total_candidates > 0 else 0.0

    _emit_promotion_decision_effect(
        promoted_count=promoted_count,
        deduped_count=deduped_count,
        total_candidates=total_candidates,
        skipped_below_threshold=skipped_below_threshold,
        rejected_count=len(rejected_by_tolerance),
        ops_dir=ops_root if (effective or ops_root.is_dir()) else None,
    )

    return {
        "promoted_ids": promoted_ids,
        "promoted_count": promoted_count,
        "hit_ids": hit_ids,
        "hit_count": deduped_count,
        "deduped_count": deduped_count,
        "yield_count": yield_count,
        "total_candidates": total_candidates,
        "effective": effective,
        "yield_rate": yield_rate,
        "rejected_by_tolerance": rejected_by_tolerance,
        "skipped_below_threshold": skipped_below_threshold,
        "jev_used": jev_used,
        "active_count": idx["active_count"],
        "index_path": str(idx_path),
    }
