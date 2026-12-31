"""Ops-directory forensics miner and friction-run harvester for rsi_propose_cells.

Pure Python 3.10+ standard library, zero external dependencies, zero LLM tokens, cross-OS.
Extracted verbatim from scripts/rsi_propose.py.
"""
from __future__ import annotations

import collections
import datetime as _dt
import fnmatch
import json
import os
import time
from pathlib import Path
from typing import Any

from ._common import (
    _ANTI_SERIAL_CATEGORY,
    _ANTI_SERIAL_MAST_CODE,
    _ERROR_TEXT_RE,
    _HIGH_TURN_LIMIT,
    _HOOK_BLOCK_RE,
    _MAST_CODE_RE,
    _RESET_TEXT_RE,
    _SLUG_RE,
    _STALL_OR_ERROR_STATUSES,
    _STALL_TEXT_RE,
    _VALID_DONE_STATUSES,
    MAST_CODES,
    REQUIRED_DONE_KEYS,
    _atomic_write_text,
    _facade_attr,
    _is_num,
    _norm_level,
    _rel_posix,
    _safe_float,
    _safe_load_json,
    _safe_load_jsonl,
    _short_text,
    _slugify,
    _utc_now_iso,
    graveyard_graph,
)


def _is_registry_or_manifest_name(name: str) -> bool:
    low = name.lower()
    return (
        fnmatch.fnmatchcase(low, "*registry*.json")
        or fnmatch.fnmatchcase(low, "manifest*.json")
    )


def _is_hook_telemetry_name(name: str) -> bool:
    low = name.lower()
    if low.endswith(".json"):
        return "hook" in low or ("telemetry" in low and not low.startswith("manifest_telemetry_"))
    if low.endswith(".jsonl"):
        return "hook" in low or "telemetry" in low
    return False


def _is_graveyard_name(path: Path) -> bool:
    low = path.name.lower()
    return low == "graveyard.jsonl"


_OPS_LEDGER_JSONL_TOKENS: tuple[str, ...] = (
    "receipt",
    "ledger",
    "events",
    "heartbeat",
    "audit",
    "notification",
    "metrics",
    "status",
    "fleet_heal",
    "drift_recompile",
)

_PROSE_ERROR_STOPWORDS: frozenset[str] = frozenset(
    {
        "none", "true", "false", "null", "unknown", "the", "a", "an", "to",
        "in", "of", "for", "with", "on", "at", "by", "from", "is", "are",
        "was", "were", "be", "been", "has", "have", "had", "not", "no",
        "that", "this", "it", "or", "and", "but", "if", "when", "then",
        "also", "only", "after", "before", "into", "over", "under", "again",
        "more", "some", "any", "all", "such", "code", "file", "line", "test",
        "tests", "run", "running", "check", "checks", "found", "seen",
        "message", "messages", "detail", "details", "handling", "handled",
        "reporting", "reported", "detected", "expected", "actual", "should",
        "must", "will", "would", "could", "can", "cannot", "never", "always",
    }
)

_REAL_ERROR_TOKEN_HINTS: tuple[str, ...] = (
    "error", "err", "exception", "fail", "timeout", "denied", "refused",
    "corrupt", "invalid", "missing", "crash", "traceback", "errno", "exit",
    "permission", "broken", "overflow", "underflow", "conflict", "deadlock",
    "assertion", "syntax", "type", "value", "key", "attribute", "import",
    "module", "runtime", "oserror", "ioerror", "jsondecode", "subprocess",
)


def _is_ops_ledger_jsonl(path: Path) -> bool:
    """Return True for operational ``.ops/*.jsonl`` ledger files (not transcripts)."""
    low = path.name.lower()
    if not low.endswith(".jsonl"):
        return False
    if any(tok in low for tok in _OPS_LEDGER_JSONL_TOKENS):
        return True
    parts = [p.lower() for p in path.parts]
    return bool(".ops" in parts and path.parent.name.lower() == ".ops" and "transcript" not in low)


def _is_real_error_signature(sig_raw: str) -> bool:
    """Filter plain prose words/sentences out of ``err:*`` scar signatures."""
    cleaned = sig_raw.strip().lower().strip("-_")
    if len(cleaned) < 3:
        return False
    tokens = [t for t in cleaned.split("-") if t]
    if not tokens:
        return False
    if all(t in _PROSE_ERROR_STOPWORDS for t in tokens):
        return False
    if len(tokens) >= 4:
        has_hint = any(
            any(h in t for h in _REAL_ERROR_TOKEN_HINTS) or any(ch.isdigit() for ch in t)
            for t in tokens
        )
        if not has_hint:
            return False
    return True


def _is_transcript_name(path: Path) -> bool:
    low = path.name.lower()
    if low == "graveyard.jsonl":
        return False
    if _is_hook_telemetry_name(path.name):
        return False
    if _is_ops_ledger_jsonl(path):
        return False
    return low.endswith(".jsonl")


def _extract_mast_codes(obj: Any) -> list[str]:
    """Extract canonical FM-1.1..FM-3.3 codes from an artifact field or text."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(code_raw: str) -> None:
        code = code_raw.upper().strip()
        if code in MAST_CODES and code not in seen:
            seen.add(code)
            found.append(code)

    if isinstance(obj, str):
        for match in _MAST_CODE_RE.finditer(obj):
            _add(match.group(1))
    elif isinstance(obj, list):
        for item in obj:
            for c in _extract_mast_codes(item):
                _add(c)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            for c in _extract_mast_codes(str(k)):
                _add(c)
            if isinstance(v, (str, list)):
                for c in _extract_mast_codes(v):
                    _add(c)
    return found


def _new_event(
    *,
    category: str,
    mast_code: str,
    signature: str,
    title: str,
    receipt: str,
    source_file: str,
    severity: str = "P1",
    wall_sec_wasted: float = 0.0,
) -> dict[str, Any]:
    mc = mast_code if mast_code in MAST_CODES else "FM-1.1"
    wasted = 0.0
    if _is_num(wall_sec_wasted):
        try:
            fval = float(wall_sec_wasted)
            if fval > 0.0:
                wasted = round(fval, 3)
        except (TypeError, ValueError):
            wasted = 0.0
    return {
        "category": category,
        "mast_code": mc,
        "signature": signature,
        "title": _short_text(title, 120),
        "receipt": _short_text(receipt, 220),
        "source_file": source_file,
        "severity": severity if severity in ("P0", "P1", "P2") else "P1",
        "wall_sec_wasted": wasted,
    }


def _is_sniper_record(entry: dict[str, Any]) -> bool:
    if entry.get("is_sniper") or entry.get("sniper"):
        return True
    for k in ("role", "pcp_role", "composable_role"):
        val = str(entry.get(k) or "").strip().lower()
        if val == "sniper" or "sniper" in val:
            return True
    for k in ("slot", "name", "id"):
        val = str(entry.get(k) or "").strip().lower()
        if "sniper" in val:
            return True
    return False


def _is_coordinator_role_or_slot(entry: dict[str, Any]) -> bool:
    for k in ("role", "pcp_role", "composable_role"):
        val = str(entry.get(k) or "").strip().lower()
        if val in ("cos", "chief_of_staff", "coordinator"):
            return True
        if "coordinator" in val or "chief_of_staff" in val:
            return True
    for k in ("slot", "name"):
        val = str(entry.get(k) or "").strip().lower()
        if "chief_of_staff" in val or "coordinator" in val:
            return True
        tokens = [t for t in _SLUG_RE.split(val) if t]
        if "cos" in tokens:
            return True
    return False


def _extract_record_level(entry: dict[str, Any]) -> str:
    return _norm_level(entry.get("pcp_level") or entry.get("level") or entry.get("role_level"))


def _extract_record_steps(entry: dict[str, Any]) -> int | None:
    for k in ("steps", "step_count"):
        if _is_num(entry.get(k)):
            return int(entry[k])
    return None


def _extract_explicit_child_count(entry: dict[str, Any]) -> int | None:
    for k in ("child_count", "children_count", "l2_count", "l3_count"):
        if _is_num(entry.get(k)):
            return int(entry[k])
    children = entry.get("children")
    if isinstance(children, list):
        return len(children)
    if _is_num(children):
        return int(children)
    return None


def _extract_touched_files_count(entry: dict[str, Any]) -> int:
    explicit_counts: list[int] = []
    for k in ("touched_files_count", "files_count"):
        if _is_num(entry.get(k)):
            explicit_counts.append(int(entry[k]))
    for k in ("touched_files", "files_touched", "files_changed"):
        val = entry.get(k)
        if isinstance(val, list):
            explicit_counts.append(len(val))
    if explicit_counts:
        return max(explicit_counts)
    fallback_counts: list[int] = []
    for k in ("owned_files", "owned_globs"):
        val = entry.get(k)
        if isinstance(val, list):
            fallback_counts.append(len(val))
    return max(fallback_counts) if fallback_counts else 0


def _extract_l3_subagents_count(entry: dict[str, Any]) -> int | None:
    for k in ("l3_subagents_count", "subagents_count", "subagent_count"):
        if _is_num(entry.get(k)):
            return int(entry[k])
    return None


def _extract_launch_ts(entry: dict[str, Any]) -> _dt.datetime | None:
    from .guard_compiler import _parse_iso_utc

    for k in ("launch_utc", "started_utc", "created_utc"):
        raw = entry.get(k)
        if isinstance(raw, str) and raw.strip():
            dt = _parse_iso_utc(raw)
            if dt is not None:
                return dt
    return None


def _extract_cid(entry: dict[str, Any]) -> str:
    for k in ("conversation_id", "cid", "id"):
        val = str(entry.get(k) or "").strip()
        if val:
            return val
    return ""


def _extract_parent_cid(entry: dict[str, Any]) -> str:
    for k in ("parent_cid", "parent_conversation_id", "parent_id"):
        val = str(entry.get(k) or "").strip()
        if val:
            return val
    return ""


def _extract_wall_sec_wasted_churn(entry: dict[str, Any], steps: int) -> float:
    explicit = _safe_float(entry.get("wall_sec_wasted"))
    if explicit is not None and explicit > 0.0:
        return round(explicit, 3)
    wall_sec = _safe_float(entry.get("wall_sec"))
    if wall_sec is not None and wall_sec > 0.0:
        return round(max(60.0, wall_sec * 0.5), 3)
    return round(max(0.0, float(steps - 30) * 10.0), 3)


def _scan_text_signals(
    text: str,
    rel: str,
    events: list[dict[str, Any]],
    error_counts: collections.Counter[str],
    error_receipts: dict[str, str],
) -> None:
    if not text:
        return
    if _HOOK_BLOCK_RE.search(text):
        events.append(
            _new_event(
                category="HOOK_FALSE_POSITIVE",
                mast_code="FM-1.2",
                signature="hook_block:guard_or_false_positive",
                title="Hook guard block or false-positive reported",
                receipt=f"{rel}: {_short_text(text, 120)}",
                source_file=rel,
                severity="P1",
            )
        )
    if _STALL_TEXT_RE.search(text):
        events.append(
            _new_event(
                category="STALL_OR_REPEATED_ERROR",
                mast_code="FM-3.1",
                signature="stall:timeout_or_idle",
                title="Stall, idle timeout, or unresponsive run detected",
                receipt=f"{rel}: {_short_text(text, 120)}",
                source_file=rel,
                severity="P1",
            )
        )
    if _RESET_TEXT_RE.search(text):
        events.append(
            _new_event(
                category="STALL_OR_REPEATED_ERROR",
                mast_code="FM-2.1",
                signature="conversation_reset:history_loss",
                title="Conversation reset or context history loss detected",
                receipt=f"{rel}: {_short_text(text, 120)}",
                source_file=rel,
                severity="P1",
            )
        )
    err_match = _ERROR_TEXT_RE.search(text)
    if err_match:
        sig_raw = _slugify(err_match.group(1), max_len=40)
        if _is_real_error_signature(sig_raw):
            sig = f"err:{sig_raw}"
            error_counts[sig] += 1
            error_receipts.setdefault(sig, f"{rel}: {_short_text(err_match.group(0), 120)}")


def mine_ops_dir(ops_dir: Path | str) -> dict[str, Any]:
    """Recursively mine an ops directory with zero LLM tokens and graceful malformed handling."""
    from .pathology_detector import (
        _check_antiserial_pathologies,
        _check_missing_metadata,
        _check_step_blowup,
    )

    gg = _facade_attr("graveyard_graph", graveyard_graph)
    root = Path(ops_dir).resolve()
    warnings: list[str] = []
    malformed_files: list[str] = []
    events: list[dict[str, Any]] = []
    existing_scars: list[dict[str, Any]] = []
    error_counts: collections.Counter[str] = collections.Counter()
    error_receipts: dict[str, str] = {}
    antiserial_records: list[tuple[dict[str, Any], str, str, str]] = []
    antiserial_containers: list[tuple[dict[str, Any], str, str]] = []

    artifact_stats: dict[str, Any] = {
        "done_files": 0,
        "pcp_cards": 0,
        "transcript_files": 0,
        "graveyard_files": 0,
        "graveyard_entries": 0,
        "manifest_telemetry_files": 0,
        "registry_or_manifest_files": 0,
        "shift_handoff_files": 0,
        "hook_telemetry_files": 0,
        "malformed_files": 0,
        "malformed_paths": [],
    }

    all_json: list[Path] = []
    all_jsonl: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in {".git", "__pycache__", "node_modules"})
        base = Path(dirpath)
        for name in sorted(filenames):
            low = name.lower()
            p = base / name
            if low.endswith(".json"):
                all_json.append(p)
            elif low.endswith(".jsonl"):
                all_jsonl.append(p)

    # 1. Process JSON files.
    for path in all_json:
        name = path.name
        low = name.lower()
        rel = _rel_posix(path, root)

        if low == "done.json":
            artifact_stats["done_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-3.2",
                        signature="done:malformed_json",
                        title="Malformed or non-object DONE.json",
                        receipt=f"{rel} failed JSON parse",
                        source_file=rel,
                        severity="P0",
                    )
                )
                continue

            missing_keys = [k for k in REQUIRED_DONE_KEYS if not str(data.get(k) or "").strip()]
            if missing_keys:
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-1.1",
                        signature="done:missing_required_keys:" + ",".join(sorted(missing_keys)),
                        title=f"DONE.json missing required keys: {', '.join(missing_keys)}",
                        receipt=f"{rel} missing={','.join(missing_keys)}",
                        source_file=rel,
                        severity="P0",
                    )
                )

            status_raw = str(data.get("status") or "").strip().lower()
            if status_raw in _STALL_OR_ERROR_STATUSES:
                events.append(
                    _new_event(
                        category="STALL_OR_REPEATED_ERROR",
                        mast_code="FM-3.1",
                        signature=f"done_status:{status_raw}",
                        title=f"Run ended with non-complete status '{status_raw}'",
                        receipt=f"{rel} status={status_raw}",
                        source_file=rel,
                        severity="P0" if status_raw in ("failed", "error") else "P1",
                    )
                )
            elif status_raw and status_raw not in _VALID_DONE_STATUSES:
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-1.5",
                        signature=f"done:invalid_status:{_slugify(status_raw, 20)}",
                        title=f"DONE.json has unrecognized status '{status_raw}'",
                        receipt=f"{rel} status={status_raw}",
                        source_file=rel,
                        severity="P1",
                    )
                )

            if data.get("gh_issue_updated") is False:
                events.append(
                    _new_event(
                        category="INVALID_DONE",
                        mast_code="FM-1.1",
                        signature="done:gh_issue_not_updated",
                        title="DONE.json reports gh_issue_updated=false",
                        receipt=f"{rel} gh_issue_updated=false",
                        source_file=rel,
                        severity="P1",
                    )
                )

            for field in ("validation_warnings", "validation_errors", "warnings", "errors"):
                vals = data.get(field)
                if isinstance(vals, list) and vals:
                    for item in vals[:5]:
                        txt = str(item)
                        if "done" in txt.lower() or "schema" in txt.lower() or "invalid" in txt.lower():
                            events.append(
                                _new_event(
                                    category="INVALID_DONE",
                                    mast_code="FM-3.3",
                                    signature=f"done:validation_issue:{_slugify(field, 20)}",
                                    title="DONE.json validation warning/error recorded",
                                    receipt=f"{rel} {field}: {_short_text(txt, 100)}",
                                    source_file=rel,
                                    severity="P1",
                                )
                            )
                        _scan_text_signals(txt, rel, events, error_counts, error_receipts)

            for t_key in ("open_tensions", "unresolved_tensions"):
                t_vals = data.get(t_key)
                if isinstance(t_vals, list):
                    for t_item in t_vals:
                        _scan_text_signals(str(t_item), rel, events, error_counts, error_receipts)

            for mc in _extract_mast_codes(
                {k: data.get(k) for k in ("mast_failure_buckets", "mast_tags", "failure_buckets", "mast_tag")}
            ):
                events.append(
                    _new_event(
                        category="STALL_OR_REPEATED_ERROR",
                        mast_code=mc,
                        signature=f"explicit_mast:{mc}",
                        title=f"Explicit MAST failure tag {mc} ({MAST_CODES[mc]})",
                        receipt=f"{rel} tagged {mc}",
                        source_file=rel,
                        severity="P1",
                    )
                )

            _check_step_blowup(data, rel, events)
            _check_missing_metadata(data, rel, "done", events)
            grp_done = str(data.get("wave") or data.get("wave_id") or "").strip() or Path(rel).parent.as_posix()
            antiserial_records.append((data, rel, grp_done, "done"))

        elif low == "pcp_card.json":
            artifact_stats["pcp_cards"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            _check_missing_metadata(data, rel, "pcp_card", events)
            _check_step_blowup(data, rel, events)
            grp_card = str(data.get("wave") or data.get("wave_id") or "").strip() or Path(rel).parent.as_posix()
            antiserial_records.append((data, rel, grp_card, "pcp_card"))

        elif low == "shift_handoff.json":
            artifact_stats["shift_handoff_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            _check_step_blowup(data, rel, events)
            for t_key in ("unresolved_tensions", "trigger_reasons"):
                vals = data.get(t_key)
                if isinstance(vals, list):
                    for item in vals:
                        _scan_text_signals(str(item), rel, events, error_counts, error_receipts)

        elif low.startswith("manifest_telemetry_") and low.endswith(".json"):
            artifact_stats["manifest_telemetry_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            grp_mt = str(data.get("wave") or data.get("wave_id") or rel)
            antiserial_containers.append((data, rel, grp_mt))
            convs = data.get("conversations")
            if isinstance(convs, list):
                for entry in convs:
                    if isinstance(entry, dict):
                        _check_step_blowup(entry, rel, events)
                        antiserial_records.append((entry, rel, grp_mt, "manifest_telemetry"))
                        if entry.get("ci_failed") is True:
                            error_counts["ci_failed"] += 1
                            error_receipts.setdefault("ci_failed", f"{rel} ci_failed=true")
            else:
                _check_step_blowup(data, rel, events)
                found_list = False
                for list_key, src_kind in (("entries", "manifest_telemetry"), ("lanes", "manifest_telemetry"), ("shifts", "manifest_shift")):
                    lst = data.get(list_key)
                    if isinstance(lst, list):
                        found_list = True
                        for entry in lst:
                            if isinstance(entry, dict):
                                antiserial_records.append((entry, rel, grp_mt, src_kind))
                if not found_list:
                    antiserial_records.append((data, rel, grp_mt, "manifest_telemetry"))

        elif _is_registry_or_manifest_name(name):
            artifact_stats["registry_or_manifest_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            if not isinstance(data, dict):
                continue
            grp_reg = str(data.get("wave") or data.get("wave_id") or rel)
            antiserial_containers.append((data, rel, grp_reg))
            convs = data.get("conversations")
            if isinstance(convs, list):
                for entry in convs:
                    if isinstance(entry, dict):
                        _check_missing_metadata(entry, rel, "registry_entry", events)
                        _check_step_blowup(entry, rel, events)
                        antiserial_records.append((entry, rel, grp_reg, "registry_entry"))
            else:
                for list_key in ("entries", "lanes", "shifts", "records"):
                    lst = data.get(list_key)
                    if isinstance(lst, list):
                        for entry in lst:
                            if isinstance(entry, dict):
                                antiserial_records.append((entry, rel, grp_reg, "registry_entry"))

        elif _is_hook_telemetry_name(name):
            artifact_stats["hook_telemetry_files"] += 1
            data = _safe_load_json(path, root, malformed_files, warnings)
            items: list[dict[str, Any]] = []
            if isinstance(data, dict):
                if isinstance(data.get("events"), list):
                    items = [x for x in data["events"] if isinstance(x, dict)]
                else:
                    items = [data]
            elif isinstance(data, list):
                items = [x for x in data if isinstance(x, dict)]
            for item in items:
                dec = str(item.get("decision") or item.get("action") or item.get("outcome") or "").lower()
                is_fp = bool(item.get("false_positive")) or dec in {"block", "deny", "blocked", "denied"}
                if is_fp:
                    hook_name = _slugify(str(item.get("hook") or item.get("guard") or "guard"), 24)
                    events.append(
                        _new_event(
                            category="HOOK_FALSE_POSITIVE",
                            mast_code="FM-1.2",
                            signature=f"hook_block:{hook_name}",
                            title=f"Hook '{hook_name}' blocked or flagged false positive",
                            receipt=f"{rel} decision={dec or 'flagged'} hook={hook_name}",
                            source_file=rel,
                            severity="P1",
                        )
                    )
                _scan_text_signals(json.dumps(item, ensure_ascii=False), rel, events, error_counts, error_receipts)

    # 2. Process JSONL files.
    for path in all_jsonl:
        rel = _rel_posix(path, root)
        if _is_graveyard_name(path):
            artifact_stats["graveyard_files"] += 1
            if gg is not None and hasattr(gg, "_materialize_graveyard_scars"):
                try:
                    rows = gg._materialize_graveyard_scars(path)
                except Exception:
                    rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            else:
                rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            artifact_stats["graveyard_entries"] += len(rows)
            for row in rows:
                existing_scars.append(row)
                for mc in _extract_mast_codes(row.get("mast_code") or row.get("mast_tags") or ""):
                    events.append(
                        _new_event(
                            category="STALL_OR_REPEATED_ERROR",
                            mast_code=mc,
                            signature=f"graveyard_recurrence:{mc}",
                            title=f"Graveyard scar pattern {mc} ({MAST_CODES[mc]})",
                            receipt=f"{rel}: {_short_text(str(row.get('symptom_pattern') or row.get('title') or row.get('summary') or row.get('scar_id') or row.get('id') or ''), 100)}",
                            source_file=rel,
                            severity="P1",
                        )
                    )
        elif _is_hook_telemetry_name(path.name):
            artifact_stats["hook_telemetry_files"] += 1
            rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            for row in rows:
                dec = str(row.get("decision") or row.get("action") or row.get("outcome") or "").lower()
                if bool(row.get("false_positive")) or dec in {"block", "deny", "blocked", "denied"}:
                    hook_name = _slugify(str(row.get("hook") or row.get("guard") or "guard"), 24)
                    events.append(
                        _new_event(
                            category="HOOK_FALSE_POSITIVE",
                            mast_code="FM-1.2",
                            signature=f"hook_block:{hook_name}",
                            title=f"Hook '{hook_name}' blocked or flagged false positive",
                            receipt=f"{rel} decision={dec or 'flagged'} hook={hook_name}",
                            source_file=rel,
                            severity="P1",
                        )
                    )
                _scan_text_signals(json.dumps(row, ensure_ascii=False), rel, events, error_counts, error_receipts)
        elif _is_transcript_name(path):
            artifact_stats["transcript_files"] += 1
            rows, _ = _safe_load_jsonl(path, root, malformed_files, warnings)
            turn_count = len(rows)
            if turn_count > _HIGH_TURN_LIMIT:
                events.append(
                    _new_event(
                        category="STEP_BUDGET_BLOWUP",
                        mast_code="FM-1.3",
                        signature="turn_blowup:transcript",
                        title=f"Transcript exceeded high turn threshold (>{_HIGH_TURN_LIMIT})",
                        receipt=f"{rel} lines={turn_count}",
                        source_file=rel,
                        severity="P1",
                    )
                )
            for row in rows:
                row_text = " ".join(
                    str(row.get(k) or "")
                    for k in ("content", "message", "text", "error", "status", "event", "reason")
                )
                _scan_text_signals(row_text, rel, events, error_counts, error_receipts)
                for mc in _extract_mast_codes(row.get("mast_code") or row.get("mast_tags") or ""):
                    events.append(
                        _new_event(
                            category="STALL_OR_REPEATED_ERROR",
                            mast_code=mc,
                            signature=f"transcript_mast:{mc}",
                            title=f"Transcript MAST tag {mc} ({MAST_CODES[mc]})",
                            receipt=f"{rel} tagged {mc}",
                            source_file=rel,
                            severity="P1",
                        )
                    )

    # Harvest MAST-TOPO-SERIAL anti-serial pathologies across collected records & containers.
    _check_antiserial_pathologies(antiserial_records, antiserial_containers, events)

    # Promote repeated identical error signatures (>= 2 occurrences) to explicit events.
    for sig, cnt in sorted(error_counts.items()):
        if cnt >= 2:
            for _ in range(cnt):
                events.append(
                    _new_event(
                        category="STALL_OR_REPEATED_ERROR",
                        mast_code="FM-1.3",
                        signature=f"repeated_error:{sig}",
                        title=f"Repeated error signature '{sig}' ({cnt} occurrences)",
                        receipt=error_receipts.get(sig, sig),
                        source_file=error_receipts.get(sig, "").split(":")[0] or "ops",
                        severity="P0",
                    )
                )

    malformed_unique = sorted(set(malformed_files))
    artifact_stats["malformed_files"] = len(malformed_unique)
    artifact_stats["malformed_paths"] = malformed_unique[:25]

    return {
        "ops_dir": str(root),
        "artifact_stats": artifact_stats,
        "events": events,
        "existing_scars": existing_scars,
        "warnings": warnings,
    }


def harvest_friction_runs(
    ops_runs_dirs: list[Path | str],
    *,
    repo_root: Path | str | None = None,
    out_receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Mine real ops runs directories, compile code guards, and run counterfactual PR replays."""
    from .borax_tournament import _resolve_repo_root
    from .guard_compiler import (
        _COUNTERFACTUAL_MISSED_TEST_PRS,
        compile_code_guards,
        compile_wave_guards,
        run_prepush_guards,
    )
    from .pathology_detector import _finding_rank_key

    _ = _facade_attr("graveyard_graph", graveyard_graph)
    _mine_fn = _facade_attr("mine_ops_dir", mine_ops_dir)
    _utc_fn = _facade_attr("_utc_now_iso", _utc_now_iso)
    _write_fn = _facade_attr("_atomic_write_text", _atomic_write_text)

    t0 = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root else _resolve_repo_root(None)
    warnings: list[str] = []
    mast_counts: collections.Counter[str] = collections.Counter()
    sig_counts: collections.Counter[str] = collections.Counter()
    sig_meta: dict[str, dict[str, Any]] = {}
    total_events = 0
    total_wall_sec_wasted = 0.0
    anti_serial_events_count = 0

    for raw_dir in ops_runs_dirs:
        d = Path(raw_dir)
        if not d.exists() or not d.is_dir():
            warnings.append(f"ops_runs_dir_missing: {d}")
            continue
        mined = _mine_fn(d)
        events = list(mined.get("events") or [])
        total_events += len(events)
        for w in mined.get("warnings") or []:
            warnings.append(str(w))
        for ev in events:
            mc = str(ev.get("mast_code") or "FM-1.1")
            cat = str(ev.get("category") or "STALL_OR_REPEATED_ERROR")
            sig = str(ev.get("signature") or "unknown")
            sev = str(ev.get("severity") or "P1")
            wasted = float(ev.get("wall_sec_wasted") or 0.0)
            total_wall_sec_wasted += wasted
            if mc == _ANTI_SERIAL_MAST_CODE or cat == _ANTI_SERIAL_CATEGORY:
                anti_serial_events_count += 1
            mast_counts[mc] += 1
            sig_counts[sig] += 1
            if sig not in sig_meta:
                sig_meta[sig] = {
                    "mast_code": mc,
                    "category": cat,
                    "signature": sig,
                    "severity": sev,
                    "title": str(ev.get("title") or sig),
                    "receipt": str(ev.get("receipt") or ""),
                    "wall_sec_wasted": 0.0,
                }
            sig_meta[sig]["wall_sec_wasted"] = round(float(sig_meta[sig]["wall_sec_wasted"]) + wasted, 3)
            if sev == "P0":
                sig_meta[sig]["severity"] = "P0"

    recurring_signatures: list[dict[str, Any]] = []
    for sig, freq in sig_counts.items():
        meta = sig_meta[sig]
        entry = {
            **meta,
            "frequency": freq,
            "reason": f"Observed {freq}x across harvested ops runs: {meta['title']}",
        }
        recurring_signatures.append(entry)
    recurring_signatures.sort(key=_finding_rank_key)
    findings: list[dict[str, Any]] = list(recurring_signatures)

    compiled_guards = compile_code_guards(findings, repo_root=root)
    compiled_wave_guards = compile_wave_guards(repo_root=root)
    wave_guard_ids = [g["guard_id"] for g in compiled_wave_guards]

    counterfactual_replays: list[dict[str, Any]] = []
    for case in _COUNTERFACTUAL_MISSED_TEST_PRS:
        changed = [case["file"]]
        res = run_prepush_guards(
            changed,
            repo_root=root,
            done_paths=None,
            tested_files=[],
            guards=compiled_guards,
        )
        missing_tests: list[str] = []
        for v in res.get("violations") or []:
            for mt in v.get("missing_tests") or []:
                if mt not in missing_tests:
                    missing_tests.append(mt)
        counterfactual_replays.append({
            "pr": case["pr"],
            "changed_files": changed,
            "would_bounce": not bool(res.get("passed")),
            "elapsed_ms": res["elapsed_ms"],
            "under_50ms": res["elapsed_ms"] < 50.0,
            "impacted_tests": res["impacted_tests"],
            "missing_tests": missing_tests,
            "violations_count": len(res["violations"]),
        })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_utc": _utc_fn(),
        "ops_runs_dirs": [str(Path(d)) for d in ops_runs_dirs],
        "total_events": total_events,
        "mast_buckets": dict(sorted(mast_counts.items())),
        "recurring_signatures": recurring_signatures,
        "compiled_guards_count": len(compiled_guards),
        "compiled_guards": compiled_guards,
        "compiled_wave_guards": compiled_wave_guards,
        "wave_guard_ids": wave_guard_ids,
        "total_wall_sec_wasted": round(total_wall_sec_wasted, 3),
        "anti_serial_events_count": anti_serial_events_count,
        "counterfactual_replays": counterfactual_replays,
        "all_under_50ms": all(r["under_50ms"] for r in counterfactual_replays),
        "all_would_bounce": all(r["would_bounce"] for r in counterfactual_replays),
        "elapsed_ms": elapsed_ms,
        "warnings": warnings,
    }
    if out_receipt_path:
        _write_fn(Path(out_receipt_path), json.dumps(receipt, indent=2) + "\n")
    return receipt


__all__ = [
    "_extract_cid", "_extract_explicit_child_count", "_extract_l3_subagents_count",
    "_extract_launch_ts", "_extract_mast_codes", "_extract_parent_cid",
    "_extract_record_level", "_extract_record_steps",
    "_extract_touched_files_count", "_extract_wall_sec_wasted_churn",
    "_is_coordinator_role_or_slot", "_is_graveyard_name", "_is_hook_telemetry_name",
    "_is_registry_or_manifest_name", "_is_sniper_record", "_is_transcript_name",
    "_new_event", "_scan_text_signals", "harvest_friction_runs", "mine_ops_dir",
]
