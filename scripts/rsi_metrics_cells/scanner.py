"""Ops directory scanner for registries, DONE.json, SHIFT_HANDOFF, and PCP cards."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _norm_role,
)
from scripts.rsi_metrics_cells.common import (
    _infer_wave_from_output_dir,
    _infer_wave_from_path,
    _is_registry_or_manifest_name,
    _load_json_file,
    _parse_iso_utc,
    _rel_label,
    _unlinked_cid,
)
from scripts.rsi_metrics_cells.records import (
    _apply_optional_telemetry,
    _dedupe_near_miss_truncated_cids,
    _extract_steps_from_reasons,
    _merge_unique_int_list,
    _merge_unique_str_list,
    _new_record,
    _set_level_with_precedence,
    _set_status_with_precedence,
    _set_wave,
)
from scripts.rsi_metrics_cells.transcripts import (
    _backfill_from_transcripts,
    _derive_mast_failure_buckets,
)


def scan_ops_dir(
    ops_dir: Path,
    *,
    brain_dir: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Scan ops_dir recursively and return (records_by_cid, discovery_stats)."""
    ops_dir = ops_dir.resolve()
    warnings: list[str] = []
    records: dict[str, dict[str, Any]] = {}

    registry_files: list[Path] = []
    done_files: list[Path] = []
    handoff_files: list[Path] = []
    pcp_dir_cards: list[Path] = []
    pcp_flat_cards: list[Path] = []

    shifts_dir = ops_dir / "shifts"
    for path in sorted(ops_dir.rglob("*.json")):
        if not path.is_file():
            continue
        name = path.name
        low = name.lower()
        if low == "done.json":
            done_files.append(path)
        elif low == "shift_handoff.json":
            handoff_files.append(path)
        elif low == "pcp_card.json":
            pcp_dir_cards.append(path)
        elif _is_registry_or_manifest_name(name):
            registry_files.append(path)
        elif path.parent == shifts_dir:
            pcp_flat_cards.append(path)

    def _get(cid: str) -> dict[str, Any]:
        if cid not in records:
            records[cid] = _new_record(cid)
        return records[cid]

    registries_parsed = 0
    registry_entries_seen = 0
    for path in registry_files:
        data = _load_json_file(path, warnings, ops_dir)
        if not isinstance(data, dict):
            continue
        convs = data.get("conversations")
        if not isinstance(convs, list):
            warnings.append(f"skipped_non_manifest: {_rel_label(path, ops_dir)} (missing conversations list)")
            continue
        registries_parsed += 1
        file_wave = _infer_wave_from_path(path, ops_dir)
        for entry_idx, entry in enumerate(convs):
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("conversation_id") or "").strip()
            if not cid:
                slot_fb = str(entry.get("slot") or "unknown").strip() or "unknown"
                cid = _unlinked_cid(path, ops_dir, file_wave, slot_fb, extra=str(entry_idx))
                warnings.append(f"missing_conversation_id: {_rel_label(path, ops_dir)} slot={slot_fb}")
            registry_entries_seen += 1
            rec = _get(cid)
            rec["has_registry"] = True
            if not rec["slot"] and isinstance(entry.get("slot"), str):
                rec["slot"] = entry["slot"].strip()
            if not rec["title"] and isinstance(entry.get("title"), str):
                rec["title"] = entry["title"].strip()

            _set_level_with_precedence(rec, entry.get("pcp_level") or entry.get("level"))
            role = _norm_role(entry.get("pcp_role") or entry.get("role"))
            if role and not rec["role"]:
                rec["role"] = role
            crole = _norm_role(entry.get("composable_role"))
            if crole and not rec["composable_role"]:
                rec["composable_role"] = crole

            eff = str(entry.get("effective_model_arg") or "").strip()
            req = str(entry.get("requested_model") or "").strip()
            mod = str(entry.get("model") or "").strip()
            if eff and rec["model_source"] != "effective_model_arg":
                rec["model"] = eff
                rec["model_source"] = "effective_model_arg"
            elif req and rec["model_source"] == "none":
                rec["model"] = req
                rec["model_source"] = "requested_model"
            elif mod and rec["model_source"] == "none":
                rec["model"] = mod
                rec["model_source"] = "model"

            launch = str(entry.get("launch_utc") or "").strip()
            if (
                launch
                and _parse_iso_utc(launch) is not None
                and (not rec["launch_utc"] or _parse_iso_utc(launch) < _parse_iso_utc(rec["launch_utc"]))  # type: ignore[operator]
            ):
                rec["launch_utc"] = launch

            parent = str(entry.get("parent_conversation_id") or data.get("parent_conversation_id") or "").strip()
            if parent and not rec["parent_conversation_id"]:
                rec["parent_conversation_id"] = parent
            if not rec["epic_issue"] and entry.get("epic_issue") is not None:
                rec["epic_issue"] = str(entry.get("epic_issue")).strip()
            if not rec["ticket_issue"] and entry.get("ticket_issue") is not None:
                rec["ticket_issue"] = str(entry.get("ticket_issue")).strip()
            _merge_unique_str_list(rec["tags"], entry.get("tags"))

            out_dir = str(entry.get("output_dir") or "").strip()
            inferred_wave = _infer_wave_from_output_dir(out_dir, ops_dir) or file_wave
            _set_wave(rec, inferred_wave, explicit=bool(inferred_wave and inferred_wave != "root"))
            _apply_optional_telemetry(rec, entry)

    # PCP cards: process per-dir pcp_card.json first, then deduplicate flat shifts/<cid>.json.
    pcp_raw_files = 0
    pcp_duplicates_removed = 0
    seen_pcp_cids: set[str] = set()
    for is_flat, path_list in ((False, pcp_dir_cards), (True, pcp_flat_cards)):
        for path in path_list:
            data = _load_json_file(path, warnings, ops_dir)
            if not isinstance(data, dict):
                continue
            cid = str(data.get("conversation_id") or "").strip()
            if not cid:
                continue
            if not (
                data.get("pcp_level")
                or data.get("level")
                or data.get("pcp_role")
                or data.get("role")
                or data.get("schema_version")
            ):
                continue
            pcp_raw_files += 1
            if cid in seen_pcp_cids:
                pcp_duplicates_removed += 1
            else:
                seen_pcp_cids.add(cid)
            rec = _get(cid)
            rec["has_pcp_card"] = True
            if not rec["slot"] and isinstance(data.get("slot"), str):
                rec["slot"] = data["slot"].strip()
            if not rec["title"] and isinstance(data.get("title"), str):
                rec["title"] = data["title"].strip()
            _set_level_with_precedence(rec, data.get("pcp_level") or data.get("level"))
            role = _norm_role(data.get("pcp_role") or data.get("role"))
            if role and not rec["role"]:
                rec["role"] = role
            crole = _norm_role(data.get("composable_role"))
            if crole and not rec["composable_role"]:
                rec["composable_role"] = crole
            eff = str(data.get("effective_model_arg") or "").strip()
            mod = str(data.get("model") or "").strip()
            if eff and rec["model_source"] != "effective_model_arg":
                rec["model"] = eff
                rec["model_source"] = "effective_model_arg"
            elif mod and rec["model_source"] == "none":
                rec["model"] = mod
                rec["model_source"] = "pcp_card"
            created = str(data.get("created_utc") or "").strip()
            if created and _parse_iso_utc(created) is not None and not rec["created_utc"]:
                rec["created_utc"] = created
            parent = str(data.get("parent_conversation_id") or "").strip()
            if parent and not rec["parent_conversation_id"]:
                rec["parent_conversation_id"] = parent
            if not rec["epic_issue"] and data.get("epic_issue") is not None:
                rec["epic_issue"] = str(data.get("epic_issue")).strip()
            if not rec["ticket_issue"] and data.get("ticket_issue") is not None:
                rec["ticket_issue"] = str(data.get("ticket_issue")).strip()
            _apply_optional_telemetry(rec, data)

            file_wave = _infer_wave_from_path(path, ops_dir)
            if not is_flat:
                _set_wave(rec, file_wave, explicit=file_wave != "root")
            elif not rec["wave"]:
                _set_wave(rec, "root", explicit=False)

    def _resolve_sibling_pcp_conversation_id(artifact_path: Path) -> str:
        pcp_path = artifact_path.parent / "pcp_card.json"
        if not pcp_path.is_file():
            return ""
        try:
            pcp_data = json.loads(pcp_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if not isinstance(pcp_data, dict):
            return ""
        cid = str(pcp_data.get("conversation_id") or "").strip()
        if cid:
            return cid
        ref = str(pcp_data.get("$ref") or "").strip()
        if ref:
            ref_candidates = [pcp_path.parent / ref, ops_dir / ref]
            for ref_path in ref_candidates:
                if not ref_path.is_file():
                    continue
                try:
                    ref_data = json.loads(ref_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(ref_data, dict):
                    ref_cid = str(ref_data.get("conversation_id") or "").strip()
                    if ref_cid:
                        return ref_cid
        return ""

    done_parsed = 0
    for path in done_files:
        data = _load_json_file(path, warnings, ops_dir)
        if not isinstance(data, dict):
            continue
        done_parsed += 1
        file_wave = _infer_wave_from_path(path, ops_dir)
        cid = str(data.get("conversation_id") or "").strip()
        cid_backfilled = False
        if not cid:
            cid = _resolve_sibling_pcp_conversation_id(path)
            if cid:
                cid_backfilled = True
        if not cid:
            slot_fb = str(data.get("slot") or path.parent.name).strip() or path.parent.name
            cid = _unlinked_cid(path, ops_dir, file_wave, slot_fb)
            warnings.append(f"missing_conversation_id: {_rel_label(path, ops_dir)} slot={slot_fb}")
        rec = _get(cid)
        if cid_backfilled and not rec.get("conversation_id_source"):
            rec["conversation_id_source"] = "pcp_card_backfill"
        rec["has_done"] = True
        if not rec["slot"] and isinstance(data.get("slot"), str):
            rec["slot"] = data["slot"].strip()
        _set_level_with_precedence(rec, data.get("pcp_level") or data.get("level"))
        role = _norm_role(data.get("pcp_role") or data.get("role"))
        if role and not rec["role"]:
            rec["role"] = role
        crole = _norm_role(data.get("composable_role"))
        if crole and not rec["composable_role"]:
            rec["composable_role"] = crole
        parent = str(data.get("parent_conversation_id") or "").strip()
        if parent and not rec["parent_conversation_id"]:
            rec["parent_conversation_id"] = parent
        _set_status_with_precedence(rec, data.get("status"))
        comp = str(data.get("completed_utc") or "").strip()
        if comp and _parse_iso_utc(comp) is not None:
            rec["completed_utc"] = comp
        launch = str(data.get("launch_utc") or "").strip()
        if launch and _parse_iso_utc(launch) is not None and not rec["launch_utc"]:
            rec["launch_utc"] = launch

        eff = str(data.get("effective_model_arg") or "").strip()
        mod = str(data.get("model") or "").strip()
        if eff and rec["model_source"] != "effective_model_arg":
            rec["model"] = eff
            rec["model_source"] = "effective_model_arg"
        elif mod and rec["model_source"] == "none":
            rec["model"] = mod
            rec["model_source"] = "done_model"

        if isinstance(data.get("gh_issue_updated"), bool):
            rec["gh_issue_updated"] = data["gh_issue_updated"]
        if isinstance(data.get("pr_url"), str) and data["pr_url"].strip():
            rec["pr_url"] = data["pr_url"].strip()
        if data.get("epic") is not None and not rec["epic_issue"]:
            rec["epic_issue"] = str(data["epic"]).strip()
        _merge_unique_int_list(rec["issues"], data.get("issues"))
        if isinstance(data.get("ticket_issue"), int) and not isinstance(data.get("ticket_issue"), bool):
            _merge_unique_int_list(rec["issues"], [data["ticket_issue"]])
        _merge_unique_str_list(rec["open_tensions"], data.get("open_tensions"))
        _set_wave(rec, file_wave, explicit=file_wave != "root")
        _apply_optional_telemetry(rec, data)

    handoffs_parsed = 0
    for path in handoff_files:
        data = _load_json_file(path, warnings, ops_dir)
        if not isinstance(data, dict):
            continue
        handoffs_parsed += 1
        file_wave = _infer_wave_from_path(path, ops_dir)
        cid = str(data.get("conversation_id") or "").strip()
        cid_backfilled = False
        if not cid:
            cid = _resolve_sibling_pcp_conversation_id(path)
            if cid:
                cid_backfilled = True
        if not cid:
            shift_fb = str(data.get("shift_id") or path.parent.name).strip() or path.parent.name
            cid = _unlinked_cid(path, ops_dir, file_wave, shift_fb)
            warnings.append(f"missing_conversation_id: {_rel_label(path, ops_dir)} shift={shift_fb}")
        rec = _get(cid)
        if cid_backfilled and not rec.get("conversation_id_source"):
            rec["conversation_id_source"] = "pcp_card_backfill"
        rec["has_handoff"] = True
        if not rec["slot"] and isinstance(data.get("shift_id"), str):
            rec["slot"] = data["shift_id"].strip()
        _set_level_with_precedence(rec, data.get("role_level"))
        parent = str(data.get("parent_conversation_id") or "").strip()
        if parent and not rec["parent_conversation_id"]:
            rec["parent_conversation_id"] = parent
        hoff_utc = str(data.get("handoff_utc") or "").strip()
        if hoff_utc and _parse_iso_utc(hoff_utc) is not None:
            rec["handoff_utc"] = hoff_utc
        t_lvl = str(data.get("trigger_level") or "").strip().lower()
        if t_lvl:
            rec["trigger_level"] = t_lvl
        _merge_unique_str_list(rec["trigger_reasons"], data.get("trigger_reasons"))
        _merge_unique_str_list(rec["unresolved_tensions"], data.get("unresolved_tensions"))
        _merge_unique_str_list(rec["verified_receipts"], data.get("verified_receipts"))

        _apply_optional_telemetry(rec, data)
        if rec["steps"] is None:
            parsed_steps = _extract_steps_from_reasons(rec["trigger_reasons"])
            if parsed_steps is not None:
                rec["steps"] = parsed_steps
                rec["step_source"] = "trigger_reason"

        _set_wave(rec, file_wave, explicit=file_wave != "root")

    # Inherit wave from parent chain for non-L0 records only present in flat shifts/<cid>.json (cycle-safe).
    def _resolve_inherited_wave(cid: str) -> str:
        cur = cid
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            node = records.get(cur)
            if node is None:
                break
            if node["wave_explicit"] and node["wave"] and node["wave"] != "root":
                return node["wave"]
            cur = node.get("parent_conversation_id") or ""
        return ""

    # Separate L0 shifts cleanly into "root" unless they explicitly belong to a non-root wave dir.
    for rec in records.values():
        if not rec["wave"]:
            rec["wave"] = "root"
        if rec["level"] == "L0" and not rec["wave_explicit"]:
            rec["wave"] = "root"
        elif rec["wave"] == "root" and not rec["wave_explicit"] and rec["level"] != "L0":
            inherited = _resolve_inherited_wave(rec["conversation_id"])
            if inherited:
                rec["wave"] = inherited
                rec["wave_explicit"] = True

    # Conservatively reconcile near-miss truncated CID typos in the exact same (wave, slot).
    _dedupe_near_miss_truncated_cids(records, warnings)

    # Honesty-ladder transcript backfill (never crashes on missing brain dir or malformed lines).
    transcript_found_count, transcript_backfilled_count = _backfill_from_transcripts(records, brain_dir, warnings)

    # Deterministic MAST failure bucket derivation from observable record & transcript signals.
    for rec in records.values():
        _derive_mast_failure_buckets(rec)

    unique_convs = len(records)
    complete_telemetry_count = sum(
        1
        for rec in records.values()
        if rec.get("steps") is not None
        and rec.get("compactions") is not None
        and (rec.get("tokens") is not None or rec.get("token_estimate") is not None)
    )
    backfill_coverage_pct = round((transcript_found_count / unique_convs) * 100.0, 1) if unique_convs > 0 else 0.0
    telemetry_coverage_pct = round((complete_telemetry_count / unique_convs) * 100.0, 1) if unique_convs > 0 else 0.0

    stats: dict[str, Any] = {
        "registries_scanned": registries_parsed,
        "registry_entries_seen": registry_entries_seen,
        "pcp_cards_raw_files": pcp_raw_files,
        "pcp_cards_deduped_count": len(seen_pcp_cids),
        "pcp_duplicates_removed": pcp_duplicates_removed,
        "done_files_scanned": done_parsed,
        "handoff_files_scanned": handoffs_parsed,
        "unique_conversations": unique_convs,
        "transcript_found_count": transcript_found_count,
        "transcript_backfilled_count": transcript_backfilled_count,
        "backfill_coverage_pct": backfill_coverage_pct,
        "telemetry_coverage_pct": telemetry_coverage_pct,
        "warnings": warnings,
    }
    return records, stats
