"""Consolidated read-only graveyard and Astra scar recall helpers."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fnmatch
import json
import os
import pathlib
import sys
from typing import Any, Sequence
from xml.sax.saxutils import escape as xml_escape

from fractalpus.memory_rollup import append_episode, compact_scope, recall_memory, rollup_status
from .blackboard_compat import post_blackboard_entry, read_blackboard_entries
from .cli import build_parser, main as cli_main
from .file_lock import DEFAULT_MAX_CHARS, DEFAULT_MAX_ITEMS, GRAVEYARD_JSONL_RELPATH, _has_invalid_receipt_sha256, _non_empty, _parse_iso_utc, config_loader
from .github_search import consult_prior_art, normalize_keywords
from .index_compiler import format_scars_for_launch, query_active_scars
from .promotion import compact_graveyard, harden_scar, migrate_graveyard, promote_candidates, quarantine_graveyard_scar, supersede_graveyard_scar
from .scar_store import (
    _is_active_verified_scar, _materialize_graveyard_scars, _normalize_symptom_for_fp,
    classify_scar_category, normalize_scar_text, record_graveyard_scar, resolve_graveyard_path,
)

_SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_TIMESTAMP_KEYS = ("last_seen_utc", "timestamp_utc", "updated_utc", "recorded_at", "created_utc", "valid_from")


def _entry_primary_text(entry: dict[str, Any]) -> str:
    for key in ("symptom_pattern", "summary", "title", "claim", "failure_mode", "reason", "hypothesis"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _entry_latest_timestamp(entry: dict[str, Any]) -> tuple[datetime | None, str]:
    best_dt, best_raw = None, ""
    for key in _TIMESTAMP_KEYS:
        raw = entry.get(key)
        if _non_empty(raw) and (dt := _parse_iso_utc(raw)) is not None and (best_dt is None or dt > best_dt):
            best_dt, best_raw = dt, str(raw).strip()
    return best_dt, best_raw


def scar_normalized_signature(entry: dict[str, Any]) -> str:
    """Compute a normalized deduplication signature for a scar record (including legacy raw records)."""
    raw = _entry_primary_text(entry)
    return _normalize_symptom_for_fp(raw) if raw else ""


def deduplicate_scars(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse scars sharing an identical normalized signature while preserving count, severity, and newest timestamp."""
    groups: list[list[dict[str, Any]]] = []
    sig_to_idx: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sig = scar_normalized_signature(entry)
        if not sig or sig not in sig_to_idx:
            if sig:
                sig_to_idx[sig] = len(groups)
            groups.append([entry])
        else:
            groups[sig_to_idx[sig]].append(entry)

    deduped: list[dict[str, Any]] = []
    for group in groups:
        best_base = group[0]
        best_dt, best_raw_ts = _entry_latest_timestamp(best_base)
        best_sev_rank = _SEVERITY_RANK.get(str(best_base.get("severity") or "").strip().upper(), 99)
        best_sev = str(best_base.get("severity") or "").strip().upper() or "P1"
        best_cat = classify_scar_category(_entry_primary_text(best_base), existing_category=str(best_base.get("category") or ""))
        total_occ, all_ids = 0, []
        for item in group:
            total_occ += max(1, int(item.get("occurrence_count") or item.get("hit_count") or 1))
            if (item_id := _entry_id(item)) != "unknown" and item_id not in all_ids:
                all_ids.append(item_id)
            item_dt, item_raw_ts = _entry_latest_timestamp(item)
            if item_dt is not None and (best_dt is None or item_dt > best_dt):
                best_dt, best_raw_ts, best_base = item_dt, item_raw_ts, item
            item_sev = str(item.get("severity") or "").strip().upper()
            if (item_rank := _SEVERITY_RANK.get(item_sev, 99)) < best_sev_rank:
                best_sev_rank, best_sev = item_rank, item_sev
            if best_cat == "unknown":
                best_cat = classify_scar_category(_entry_primary_text(item), existing_category=str(item.get("category") or ""))
        merged = dict(best_base)
        if raw_text := _entry_primary_text(merged):
            norm_text = normalize_scar_text(raw_text)
            if len(group) > 1 or "summary" in merged or "symptom_pattern" in merged:
                merged["summary"], merged["symptom_pattern"] = norm_text, norm_text
        merged["category"] = best_cat
        merged["occurrence_count"] = total_occ
        if len(group) > 1:
            merged["severity"] = best_sev
            merged["hit_count"] = max(int(merged.get("hit_count") or 0), total_occ)
            if best_raw_ts:
                merged["last_seen_utc"] = best_raw_ts
            if dup_ids := sorted(i for i in all_ids if i != _entry_id(merged)):
                merged["duplicate_ids"] = dup_ids
        deduped.append(merged)
    return deduped


# ---------------------------------------------------------------------------
# Consolidated Read-Only Recall (from scripts/graveyard_recall.py)
# ---------------------------------------------------------------------------


def _entry_id(entry: dict[str, Any]) -> str:
    for key in ("id", "scar_id", "target_id", "entry_id"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "unknown"


def _entry_text_blob(entry: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "id", "scar_id", "title", "summary", "symptom_pattern", "claim", "hypothesis", "reason",
        "failure_mode", "lesson", "fix", "falsifying_receipt", "receipt", "tags", "topics",
        "keywords", "paths", "files", "file", "path", "module", "component", "owned_globs",
    ):
        val = entry.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
        elif isinstance(val, list):
            parts.extend(str(item) for item in val if item is not None)
    tm = entry.get("trigger_matcher")
    if isinstance(tm, dict):
        for k in ("file_globs", "symbols", "tools", "command_regex"):
            v = tm.get(k)
            if isinstance(v, str) and v:
                parts.append(v)
            elif isinstance(v, list):
                parts.extend(str(item) for item in v if item is not None)
    return " ".join(parts).lower()


def _entry_paths(entry: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("paths", "files", "touched_paths", "affected_paths", "owned_globs"):
        val = entry.get(key)
        if isinstance(val, list):
            found.extend(str(item).strip() for item in val if str(item).strip())
        elif isinstance(val, str) and val.strip():
            found.append(val.strip())
    tm = entry.get("trigger_matcher")
    if isinstance(tm, dict) and isinstance(tm.get("file_globs"), list):
        found.extend(str(item).strip() for item in tm["file_globs"] if str(item).strip())
    for key in ("path", "file", "source_file"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
    return found


def _matches_path_query(entry: dict[str, Any], queries: Sequence[str]) -> bool:
    if not queries:
        return True
    candidate_paths = _entry_paths(entry)
    blob = _entry_text_blob(entry)
    for raw_q in queries:
        q = raw_q.strip()
        if not q:
            continue
        q_norm = q.replace("\\", "/")
        q_low = q_norm.lower()
        for cand in candidate_paths:
            cand_norm = cand.replace("\\", "/")
            cand_low = cand_norm.lower()
            if q_low in cand_low or fnmatch.fnmatch(cand_low, q_low) or fnmatch.fnmatch(cand_norm, q_norm):
                return True
        if q_low in blob:
            return True
    return False


def _matches_keyword_query(entry: dict[str, Any], keywords: Sequence[str]) -> bool:
    if not keywords:
        return True
    blob = _entry_text_blob(entry)
    for raw_kw in keywords:
        kw = raw_kw.strip().lower()
        if kw and kw in blob:
            return True
    return False


def _matches_filters(
    entry: dict[str, Any],
    paths: Sequence[str],
    keywords: Sequence[str],
) -> bool:
    has_paths = any(p.strip() for p in paths)
    has_keywords = any(k.strip() for k in keywords)
    if not has_paths and not has_keywords:
        return True
    return _matches_path_query(entry, paths if has_paths else ()) and _matches_keyword_query(
        entry, keywords if has_keywords else ()
    )


def load_graveyard_entries(
    path: pathlib.Path | str,
    *,
    recorded_before_dt: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load graveyard JSONL records and materialize lifecycle events in memory (never mutates disk)."""
    p = pathlib.Path(path)
    warnings: list[str] = []
    if not p.is_file():
        return ([], [f"missing graveyard file: {path}"])

    records: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    corrupt_count = 0

    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    corrupt_count += 1
                    continue
                if not isinstance(obj, dict):
                    corrupt_count += 1
                    continue
                if recorded_before_dt is not None and not _recorded_before_ok(obj, recorded_before_dt):
                    continue

                event_type = str(obj.get("event") or obj.get("type") or "").strip().lower()
                if event_type in ("supersede", "superseded"):
                    target = by_id.get(str(obj.get("target_id") or "").strip())
                    if target is not None:
                        target["status"] = target["antibody_state"] = "superseded"
                        target["superseded_by"] = obj.get("superseded_by") if _non_empty(obj.get("superseded_by")) else (obj.get("by") if _non_empty(obj.get("by")) else f"event@{line_no}")
                    continue
                if event_type in ("quarantine", "quarantined"):
                    target = by_id.get(str(obj.get("target_id") or "").strip())
                    if target is not None:
                        target["quarantined"], target["status"], target["antibody_state"] = True, "quarantined", "expired"
                        if _non_empty(obj.get("reason")):
                            target["quarantine_reason"] = obj.get("reason")
                    continue
                if event_type == "harden":
                    target = by_id.get(str(obj.get("target_id") or "").strip())
                    if target is not None:
                        target["status"] = target["antibody_state"] = "hardened_by_test"
                        if _non_empty(obj.get("repro_test_path")):
                            target["repro_test_path"] = obj.get("repro_test_path")
                    continue
                if event_type == "expire":
                    target = by_id.get(str(obj.get("target_id") or "").strip())
                    if target is not None:
                        target["status"] = target["antibody_state"] = "expired"
                        if _non_empty(obj.get("expiry_condition")):
                            target["expiry_condition"] = obj.get("expiry_condition")
                        if _non_empty(obj.get("valid_to")):
                            target["valid_to"] = obj.get("valid_to")
                    continue
                if event_type in ("hit", "prevented"):
                    target = by_id.get(str(obj.get("target_id") or "").strip())
                    if target is not None:
                        cnt_key = "hit_count" if event_type == "hit" else "prevented_count"
                        target[cnt_key] = int(target.get(cnt_key) or 0) + 1
                    continue

                entry = dict(obj)
                entry["_source_path"] = str(p)
                entry["_source_line"] = line_no
                records.append(entry)
                rec_id = _entry_id(entry)
                if rec_id != "unknown":
                    by_id[rec_id] = entry
    except OSError as exc:
        warnings.append(f"failed reading graveyard file {path}: {exc}")
        return ([], warnings)

    if corrupt_count:
        warnings.append(f"skipped {corrupt_count} corrupt/non-dict line(s) in {path}")
    return (records, warnings)


def load_astra_scars(
    paths: Sequence[pathlib.Path | str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load optional Astra scar packs from `.jsonl` or `.json` files."""
    scars: list[dict[str, Any]] = []
    warnings: list[str] = []

    for raw_path in paths:
        p = pathlib.Path(raw_path)
        if not p.is_file():
            warnings.append(f"missing scar pack: {raw_path}")
            continue

        suffix = p.suffix.lower()
        corrupt_count = 0

        try:
            if suffix == ".jsonl":
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for line_no, raw_line in enumerate(fh, start=1):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except (json.JSONDecodeError, ValueError):
                            corrupt_count += 1
                            continue
                        if not isinstance(obj, dict):
                            corrupt_count += 1
                            continue
                        rec = dict(obj)
                        rec["_source_path"] = str(p)
                        rec["_source_line"] = line_no
                        scars.append(rec)
            else:
                text = p.read_text(encoding="utf-8", errors="replace")
                try:
                    payload = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    warnings.append(f"corrupt JSON in scar pack: {raw_path}")
                    continue

                items: list[Any] | None = None
                if isinstance(payload, list):
                    items = payload
                elif isinstance(payload, dict):
                    if isinstance(payload.get("scars"), list):
                        items = payload["scars"]
                    elif isinstance(payload.get("records"), list):
                        items = payload["records"]
                    else:
                        corrupt_count += 1
                else:
                    corrupt_count += 1

                if items is not None:
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            corrupt_count += 1
                            continue
                        rec = dict(item)
                        rec["_source_path"] = str(p)
                        rec["_source_line"] = None
                        rec["_source_index"] = idx
                        scars.append(rec)
        except OSError as exc:
            warnings.append(f"failed reading scar pack {raw_path}: {exc}")
            continue

        if corrupt_count:
            warnings.append(f"skipped {corrupt_count} corrupt/non-dict item(s) in {raw_path}")

    return (scars, warnings)


def _valid_from_ok(entry: dict[str, Any], as_of_dt: datetime) -> bool:
    raw = entry.get("valid_from")
    if not _non_empty(raw):
        return True
    dt = _parse_iso_utc(raw)
    return dt is None or dt <= as_of_dt


def _recorded_before_ok(entry: dict[str, Any], recorded_before_dt: datetime | None) -> bool:
    if recorded_before_dt is None:
        return True
    for key in ("created_utc", "recorded_at", "ts_utc", "timestamp", "recorded_utc", "event_utc", "updated_utc"):
        raw = entry.get(key)
        if _non_empty(raw):
            dt = _parse_iso_utc(raw)
            if dt is not None:
                return dt <= recorded_before_dt
    return True


def classify_graveyard_entry(
    entry: dict[str, Any],
    *,
    now_dt: datetime | None = None,
) -> tuple[str, str]:
    """Classify a graveyard entry as `('verified', 'active')` or `('stale', reason)`."""
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    status = str(entry.get("status") or "").strip().lower()
    state = str(entry.get("antibody_state") or "").strip().lower()
    if _non_empty(entry.get("superseded_by")) or status == "superseded" or state == "superseded":
        return ("stale", "superseded")
    if _non_empty(entry.get("invalid_at")):
        return ("stale", "invalidated")
    if entry.get("quarantined") is True or status == "quarantined":
        return ("stale", "quarantined")
    if status == "hardened_by_test" or state == "hardened_by_test":
        return ("stale", "hardened_by_test")
    if status == "expired" or state == "expired":
        return ("stale", "expired")

    expires_raw = entry.get("valid_to") or entry.get("expires_utc")
    if _non_empty(expires_raw):
        expires_dt = _parse_iso_utc(expires_raw)
        if expires_dt is not None and expires_dt <= now_dt:
            return ("stale", "expired")

    if not _valid_from_ok(entry, now_dt):
        return ("stale", "not_yet_valid")

    if entry.get("trust_tier") != "receipt_verified" or entry.get("receipt_verified") is False:
        return ("stale", "unverified_note")
    if not _non_empty(entry.get("falsifying_receipt")):
        return ("stale", "missing_receipt")
    if entry.get("falsifying_receipt_sha256") is not None and _has_invalid_receipt_sha256(entry):
        return ("stale", "invalid_receipt_sha256")

    return ("verified", "active")


def _resolve_ops_runtime_dir(repo_root: pathlib.Path, ops_runtime_dir: pathlib.Path | str | None) -> pathlib.Path | None:
    if ops_runtime_dir is not None:
        raw = str(ops_runtime_dir).strip()
        return pathlib.Path(raw) if raw else None
    env_val = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_val:
        return pathlib.Path(env_val)
    try:
        cfg = config_loader.resolve_paths(repo_root)
        raw_dir = cfg.get("ops_runtime_dir") if isinstance(cfg, dict) else None
        if isinstance(raw_dir, str) and raw_dir.strip():
            return pathlib.Path(raw_dir.strip())
    except Exception:
        return None
    return None


def discover_graveyard_paths(
    repo_root: pathlib.Path | str, *, ops_runtime_dir: pathlib.Path | str | None = None,
    home_dir: pathlib.Path | str | None = None,
) -> list[pathlib.Path]:
    """Return canonical ordered, deduplicated candidate graveyard JSONL paths."""
    root = pathlib.Path(repo_root)
    runtime_dir = _resolve_ops_runtime_dir(root, ops_runtime_dir)
    home = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()
    raw_candidates = [config_loader.resolve_ops_root(root) / "graveyard.jsonl", root / GRAVEYARD_JSONL_RELPATH]
    if runtime_dir is not None and str(runtime_dir).strip():
        raw_candidates.extend((runtime_dir / GRAVEYARD_JSONL_RELPATH, runtime_dir / "graveyard.jsonl"))
    raw_candidates.append(home / ".config" / "fractalpus" / "graveyard.jsonl")
    seen: set[str] = set()
    ordered: list[pathlib.Path] = []
    for candidate in raw_candidates:
        if (key := str(candidate.resolve())) not in seen:
            seen.add(key)
            ordered.append(candidate)
    return ordered


def seed_graveyard_entry(
    entry: dict[str, Any],
    path: pathlib.Path | str | None = None,
    *,
    repo_root: pathlib.Path | str = ".",
) -> bool:
    """Idempotently append a graveyard entry if its ID is not already present."""
    if not isinstance(entry, dict):
        raise ValueError("graveyard entry must be a dict")
    rec_id = _entry_id(entry)
    if rec_id == "unknown":
        raise ValueError("graveyard entry must have a non-empty id/scar_id/target_id/entry_id")

    target = (
        pathlib.Path(path)
        if path is not None
        else config_loader.resolve_ops_root(repo_root) / "graveyard.jsonl"
    )
    if target.is_file():
        existing, _ = load_graveyard_entries(target)
        if any(_entry_id(item) == rec_id for item in existing):
            return False

    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return True


def query_graveyard_recall(
    repo_root: pathlib.Path | str,
    *,
    paths: Sequence[str] = (),
    keywords: Sequence[str] = (),
    graveyard_path: pathlib.Path | str | None = None,
    ops_runtime_dir: pathlib.Path | str | None = None,
    scar_paths: Sequence[pathlib.Path | str] = (),
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Run a pure read-only recall query across graveyard and Astra scar packs."""
    root = pathlib.Path(repo_root)
    now_dt = _parse_iso_utc(now_utc) if now_utc else datetime.now(timezone.utc)

    warnings: list[str] = []
    sources_checked: list[str] = []
    gy_entries: list[dict[str, Any]] = []

    if graveyard_path is not None:
        gy_path = pathlib.Path(graveyard_path)
        sources_checked.append(str(gy_path))
        gy_entries, gy_warnings = load_graveyard_entries(gy_path)
        warnings.extend(gy_warnings)
    else:
        candidates = discover_graveyard_paths(root, ops_runtime_dir=ops_runtime_dir)
        sources_checked.extend(str(p) for p in candidates)
        existing_candidates = [p for p in candidates if p.is_file()]
        if not existing_candidates:
            warnings.append(
                f"missing graveyard file: {config_loader.resolve_ops_root(root) / 'graveyard.jsonl'}"
            )
        else:
            seen_ids: set[str] = set()
            for candidate in existing_candidates:
                loaded, cand_warnings = load_graveyard_entries(candidate)
                warnings.extend(cand_warnings)
                for entry in loaded:
                    rec_id = _entry_id(entry)
                    if rec_id != "unknown":
                        if rec_id in seen_ids:
                            continue
                        seen_ids.add(rec_id)
                    gy_entries.append(entry)

    verified_dead_ends: list[dict[str, Any]] = []
    stale_entries: list[dict[str, Any]] = []

    for entry in gy_entries:
        if not _matches_filters(entry, paths, keywords):
            continue
        bucket, reason = classify_graveyard_entry(entry, now_dt=now_dt)
        if bucket == "verified":
            verified_dead_ends.append(entry)
        else:
            stale_copy = dict(entry)
            stale_copy["_stale_reason"] = reason
            stale_entries.append(stale_copy)

    for sp in scar_paths:
        sources_checked.append(str(pathlib.Path(sp)))
    raw_scars, scar_warnings = load_astra_scars(scar_paths)
    warnings.extend(scar_warnings)

    astra_scars = [s for s in raw_scars if _matches_filters(s, paths, keywords)]

    verified_dead_ends = deduplicate_scars(verified_dead_ends)
    stale_entries = deduplicate_scars(stale_entries)

    return {
        "verified_dead_ends": verified_dead_ends,
        "stale_entries": stale_entries,
        "astra_scars": astra_scars,
        "warnings": warnings,
        "sources_checked": sources_checked,
    }


def bi_temporal_scar_recall(
    repo_root: pathlib.Path | str,
    *,
    scope_id: str = "graveyard",
    paths: Sequence[str] = (),
    keywords: Sequence[str] = (),
    as_of_utc: str | None = None,
    recorded_before_utc: str | None = None,
    graveyard_path: pathlib.Path | str | None = None,
    rollup_base_dir: pathlib.Path | str | None = None,
    include_rollup: bool = True,
    include_blackboard: bool = False,
    include_prior_art: bool = False,
    max_chars: int = 700,
    limit: int = 5,
) -> dict[str, Any]:
    """Run bi-temporal scar recall across valid time, transaction time, rollup, blackboard, and prior art."""
    root = pathlib.Path(repo_root)
    if _non_empty(as_of_utc):
        as_of_dt = _parse_iso_utc(as_of_utc)
        if as_of_dt is None:
            raise ValueError(f"Invalid as_of_utc timestamp: {as_of_utc!r}")
    else:
        as_of_dt = datetime.now(timezone.utc)
    as_of_iso = as_of_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if _non_empty(recorded_before_utc):
        recorded_before_dt = _parse_iso_utc(recorded_before_utc)
        if recorded_before_dt is None:
            raise ValueError(f"Invalid recorded_before_utc timestamp: {recorded_before_utc!r}")
        recorded_before_iso: str | None = recorded_before_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        recorded_before_dt = None
        recorded_before_iso = None

    eff_limit = max(0, int(limit))
    is_historical = bool(_non_empty(as_of_utc) or _non_empty(recorded_before_utc))
    norm_keywords = normalize_keywords(keywords)
    gy_path = resolve_graveyard_path(root, graveyard_path=graveyard_path)
    warnings: list[str] = []
    gy_entries, gy_warnings = load_graveyard_entries(gy_path, recorded_before_dt=recorded_before_dt)
    warnings.extend(gy_warnings)
    verified_dead_ends: list[dict[str, Any]] = []
    stale_entries: list[dict[str, Any]] = []
    for entry in gy_entries:
        if not _recorded_before_ok(entry, recorded_before_dt) or not _matches_filters(entry, paths, norm_keywords):
            continue
        bucket, reason = classify_graveyard_entry(entry, now_dt=as_of_dt)
        if bucket == "verified":
            verified_dead_ends.append(entry)
        else:
            stale_copy = dict(entry)
            stale_copy["_stale_reason"] = reason
            stale_entries.append(stale_copy)
    verified_dead_ends = deduplicate_scars(verified_dead_ends)
    stale_entries = deduplicate_scars(stale_entries)
    if limit >= 0:
        verified_dead_ends = verified_dead_ends[:eff_limit]

    active_index_scars: list[dict[str, Any]] = []
    if gy_path.is_file() and eff_limit > 0:
        if recorded_before_dt is not None:
            active_index_scars = deduplicate_scars([
                dict(e)
                for e in verified_dead_ends
                if _is_active_verified_scar(e, now_dt=as_of_dt)
            ])[:eff_limit]
        else:
            mat_scars = _materialize_graveyard_scars(gy_path, now_dt=as_of_dt)
            fetch_limit = max(eff_limit, len(mat_scars)) if mat_scars else eff_limit
            try:
                raw_active = query_active_scars(
                    root, owned_globs=paths or None, tags=norm_keywords or None,
                    limit=fetch_limit, now_utc=as_of_iso, graveyard_path=gy_path,
                )
                active_index_scars = deduplicate_scars([
                    s for s in raw_active
                    if _valid_from_ok(s, as_of_dt) and _is_active_verified_scar(s, now_dt=as_of_dt)
                ])[:eff_limit]
            except ValueError as exc:
                warnings.append(f"active index query skipped: {exc}")

    memory_rollup: list[dict[str, Any]] = []
    if include_rollup and eff_limit > 0:
        try:
            base_dir = (
                pathlib.Path(rollup_base_dir) if rollup_base_dir is not None
                else (config_loader.resolve_ops_root(root) / "memory_rollups")
            )
            query_text = " ".join(norm_keywords) if norm_keywords else " ".join(str(p) for p in paths if str(p).strip())
            if rollup_status(scope_id, base_dir=base_dir).get("exists"):
                fetch_n = max(eff_limit * 4, 20) if is_historical else eff_limit
                raw_rollup = recall_memory(scope_id, query_text, max_chars=max_chars, limit=fetch_n, base_dir=base_dir)
                if is_historical:
                    cutoff_dt = recorded_before_dt or as_of_dt
                    memory_rollup = [
                        item for item in raw_rollup
                        if isinstance(item, dict) and _recorded_before_ok(item, cutoff_dt) and _valid_from_ok(item, as_of_dt)
                    ][:eff_limit]
                else:
                    memory_rollup = raw_rollup[:eff_limit]
        except (ValueError, OSError) as exc:
            warnings.append(f"memory rollup recall skipped: {exc}")

    blackboard_entries: list[dict[str, Any]] = []
    if include_blackboard and eff_limit > 0:
        try:
            bb_scope = "" if scope_id == "graveyard" else scope_id
            bb_raw = read_blackboard_entries(scope=bb_scope, kind="graveyard", limit=0, for_injection=True, cwd=root)
            blackboard_entries = [
                e for e in bb_raw if _recorded_before_ok(e, recorded_before_dt) and _valid_from_ok(e, as_of_dt)
            ][-eff_limit:]
        except (ValueError, OSError) as exc:
            warnings.append(f"blackboard recall skipped: {exc}")

    prior_art: dict[str, Any] = {}
    if include_prior_art and norm_keywords and eff_limit > 0:
        report = consult_prior_art(
            norm_keywords, repo_root=root, graveyard_path=gy_path, include_gh=False, max_matches=eff_limit
        )
        warnings.extend(report.get("warnings") or [])
        if is_historical:
            allowed_ids = {_entry_id(e) for e in verified_dead_ends}
            raw_matches = report.get("matches")
            if isinstance(raw_matches, dict):
                report = dict(report)
                filtered_matches = dict(raw_matches)
                if isinstance(raw_matches.get("graveyard"), list):
                    filtered_matches["graveyard"] = [
                        m for m in raw_matches["graveyard"]
                        if isinstance(m, dict) and _entry_id(m) in allowed_ids
                    ][:eff_limit]
                report["matches"] = filtered_matches
            elif isinstance(raw_matches, list):
                report = dict(report)
                report["matches"] = [
                    m for m in raw_matches
                    if isinstance(m, dict) and _entry_id(m) in allowed_ids
                ][:eff_limit]
        prior_art = report

    return {
        "verified_dead_ends": verified_dead_ends,
        "stale_entries": stale_entries,
        "active_index_scars": active_index_scars,
        "memory_rollup": memory_rollup,
        "blackboard_entries": blackboard_entries,
        "prior_art": prior_art,
        "as_of_utc": as_of_iso,
        "recorded_before_utc": recorded_before_iso,
        "warnings": warnings,
    }


def record_scar_episode(
    scope_id: str,
    episode: dict[str, Any],
    *,
    base_dir: str | pathlib.Path = ".ops/memory_rollups",
    compact: bool = True,
) -> dict[str, Any]:
    """Append a scar episode to the memory rollup and optionally compact."""
    appended = append_episode(scope_id, episode, base_dir=base_dir)
    compacted = compact_scope(scope_id, base_dir=base_dir) if compact else None
    return {"episode": appended, "compacted": compacted}


def record_recall_blackboard_note(scope: str, message: str, **kwargs: Any) -> dict[str, Any]:
    """Post a recall note to the blackboard (default kind='graveyard')."""
    return post_blackboard_entry(scope=scope, kind=kwargs.pop("kind", "graveyard"), message=message, **kwargs)


def record_verified_scar(repo_root: pathlib.Path | str, **kwargs: Any) -> dict[str, Any]:
    """Record a validated graveyard scar via `scar_store.record_graveyard_scar`."""
    return record_graveyard_scar(repo_root, **kwargs)


def format_recall_launch_brief(
    repo_root: pathlib.Path | str,
    *,
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    graveyard_path: pathlib.Path | str | None = None,
) -> str:
    """Render a launch brief of active receipt-verified scars."""
    return format_scars_for_launch(repo_root, owned_globs=owned_globs, tags=tags, graveyard_path=graveyard_path)


_LIFECYCLE_ACTIONS = {
    "promote": promote_candidates,
    "harden": harden_scar,
    "supersede": supersede_graveyard_scar,
    "quarantine": quarantine_graveyard_scar,
    "compact": compact_graveyard,
    "migrate": migrate_graveyard,
}


def apply_scar_lifecycle(action: str, repo_root: pathlib.Path | str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch a graveyard scar lifecycle mutation by action name."""
    fn = _LIFECYCLE_ACTIONS.get(str(action or "").strip().lower())
    if fn is None:
        raise ValueError(f"Unknown lifecycle action {action!r}; expected one of {sorted(_LIFECYCLE_ACTIONS)}.")
    return fn(repo_root, **kwargs)


def build_graveyard_cli_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """Return the graveyard CLI argument parser."""
    return build_parser(prog=prog)


def run_graveyard_cli(argv: list[str] | None = None) -> int:
    """Invoke the graveyard CLI entry point."""
    return cli_main(argv)


def _format_citation(entry: dict[str, Any]) -> str:
    src = str(entry.get("_source_path") or "unknown")
    line = entry.get("_source_line")
    idx = entry.get("_source_index")
    rec_id = _entry_id(entry)
    if isinstance(line, int):
        loc = f"{src}:{line}"
    elif isinstance(idx, int):
        loc = f"{src}[{idx}]"
    else:
        loc = src
    return f"[cite: {loc} id={rec_id}]"


def _format_item_text(entry: dict[str, Any], *, stale_reason: str | None = None) -> str:
    summary_text = " ".join(_entry_primary_text(entry).split())
    prefix = f"[{stale_reason}] " if stale_reason else ""
    cite = _format_citation(entry)
    return f"- {prefix}{summary_text} {cite}" if summary_text else f"- {prefix}{cite}"


def render_graveyard_recall(
    result: dict[str, Any],
    *,
    max_items: int = DEFAULT_MAX_ITEMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Render a `<graveyard_recall>` XML block with citations and explicit truncation."""
    verified: list[dict[str, Any]] = list(result.get("verified_dead_ends") or [])
    stale: list[dict[str, Any]] = list(result.get("stale_entries") or [])
    scars: list[dict[str, Any]] = list(result.get("astra_scars") or [])
    warnings: list[str] = list(result.get("warnings") or [])

    total_matched = len(verified) + len(stale) + len(scars)
    limit_items = max(0, int(max_items))
    limit_chars = max(0, int(max_chars))

    ordered_items: list[tuple[str, str]] = []
    for entry in verified:
        ordered_items.append(("verified_dead_ends", _format_item_text(entry)))
    for entry in stale:
        reason = str(entry.get("_stale_reason") or "stale")
        ordered_items.append(("stale_entries", _format_item_text(entry, stale_reason=reason)))
    for entry in scars:
        ordered_items.append(("astra_scars", _format_item_text(entry)))

    def _assemble(grouped: dict[str, list[str]], omitted_count: int, is_truncated: bool) -> str:
        lines = [f'<graveyard_recall total_matched="{total_matched}" omitted="{omitted_count}" truncated="{"true" if is_truncated else "false"}">']
        for section in ("verified_dead_ends", "stale_entries", "astra_scars"):
            lines.append(f"  <{section}>")
            lines.extend(f"    {xml_escape(item)}" for item in grouped[section])
            lines.append(f"  </{section}>")
        if warnings:
            lines.append("  <warnings>")
            lines.extend(f"    - {xml_escape(str(w))}" for w in warnings)
            lines.append("  </warnings>")
        lines.append("</graveyard_recall>")
        return "\n".join(lines)

    grouped: dict[str, list[str]] = {"verified_dead_ends": [], "stale_entries": [], "astra_scars": []}
    included = 0
    for section, line_text in ordered_items:
        if included >= limit_items:
            break
        grouped[section].append(line_text)
        included += 1
        if limit_chars and len(_assemble(grouped, total_matched - included, (total_matched - included) > 0)) > limit_chars:
            grouped[section].pop()
            included -= 1
            break
    omitted = max(0, total_matched - included)
    rendered = _assemble(grouped, omitted, omitted > 0)
    return _assemble(grouped, omitted, True) if (limit_chars and len(rendered) > limit_chars) else rendered


def build_recall_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="graveyard_recall", description="Read-only graveyard and Astra scar recall helper.")
    parser.add_argument("--repo-root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--graveyard-path", default=None, help="Explicit path to graveyard.jsonl.")
    parser.add_argument("--ops-runtime-dir", default=None, help="Optional runtime directory.")
    parser.add_argument("--scar-pack", action="append", default=[], help="Optional Astra scar pack.")
    parser.add_argument("--path", action="append", default=[], help="Filter by path glob or substring.")
    parser.add_argument("--keyword", action="append", default=[], help="Filter by keyword substring.")
    parser.add_argument("--max-items", type=int, default=DEFAULT_MAX_ITEMS)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--now-utc", default=None)
    parser.add_argument("--json", action="store_true", help="Emit raw JSON result instead of XML.")
    return parser


def recall_main(argv: list[str] | None = None) -> int:
    args = build_recall_parser().parse_args(argv)
    result = query_graveyard_recall(
        args.repo_root, paths=args.path, keywords=args.keyword, graveyard_path=args.graveyard_path,
        ops_runtime_dir=args.ops_runtime_dir, scar_paths=args.scar_pack, now_utc=args.now_utc,
    )
    if args.json:
        json.dump(result, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render_graveyard_recall(result, max_items=args.max_items, max_chars=args.max_chars) + "\n")
    return 0
