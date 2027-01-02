"""Graveyard v2.0 scar persistence, friction-family dedupe, and systemic cure synthesis."""

from __future__ import annotations

import inspect
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

from .constants import (
    _FRICTION_FAMILIES_LOCK,
    _GRAVEYARD_LOCK,
    _INDEX_TOKEN_RE,
    FAILURE_FAMILY_CATALOG,
    FRICTION_FAMILIES_RELPATH,
    GRAVEYARD_INDEX_RELPATH,
    GRAVEYARD_JSONL_RELPATH,
    GRAVEYARD_SCHEMA_VERSION,
    MAX_ACTIVE_SCARS_CAP,
    MAX_ADVICE_CHARS,
    SCHEMA_VERSION,
    SEVERITY_BY_FAILURE_CLASS,
)
from .s0_parser import (
    _build_trigger_matcher,
    _extract_file_globs,
    _extract_symbols,
    _load_graveyard_graph_module,
    _normalize_symptom_text,
    _utc_now_iso,
    compute_falsifying_receipt,
    compute_fingerprint,
    parse_pytest_failures,
)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        for attempt in range(5):
            try:
                os.replace(tmp_name, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl_line(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for attempt in range(5):
        fd = -1
        try:
            fd = os.open(str(path), flags, 0o644)
            view = memoryview(line_bytes)
            written = 0
            while written < len(line_bytes):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(f"Short write appending to {path}")
                written += n
            try:
                os.fsync(fd)
            except OSError:
                pass
            return
        except PermissionError:
            if attempt >= 4:
                raise
            time.sleep(0.02 * (attempt + 1))
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _load_graveyard_records_stdlib(gy_path: Path) -> list[dict[str, Any]]:
    if not gy_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for raw_line in gy_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            _LOG.debug("Skipping malformed JSONL record in %s: %s", gy_path, exc)
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _materialize_graveyard_v2_stdlib(gy_path: Path) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for rec in _load_graveyard_records_stdlib(gy_path):
        event = str(rec.get("event") or "").strip().lower()
        rec_scar_id = str(rec.get("scar_id") or rec.get("id") or "").strip()

        if event == "hit":
            target = by_id.get(rec_scar_id)
            if target is not None:
                raw_hits = rec.get("hit_count")
                if isinstance(raw_hits, int) and not isinstance(raw_hits, bool):
                    target["hit_count"] = max(int(target.get("hit_count", 1)), raw_hits)
                else:
                    target["hit_count"] = int(target.get("hit_count", 1)) + 1
                if rec.get("antibody_state"):
                    target["antibody_state"] = str(rec["antibody_state"])
                if rec.get("last_seen_utc"):
                    target["last_seen_utc"] = str(rec["last_seen_utc"])
                if rec.get("falsifying_receipt"):
                    target["falsifying_receipt"] = rec["falsifying_receipt"]
            continue

        if event == "supersede":
            target_id = str(rec.get("target_id") or rec_scar_id).strip()
            target = by_id.get(target_id)
            if target is not None:
                target["superseded_by"] = str(rec.get("superseded_by") or "").strip() or None
                target["valid_to"] = str(rec.get("invalid_at") or rec.get("valid_to") or "").strip() or None
                target["antibody_state"] = "superseded"
            continue

        if event == "quarantine":
            target_id = str(rec.get("target_id") or rec_scar_id).strip()
            target = by_id.get(target_id)
            if target is not None:
                target["quarantined"] = True
                target["antibody_state"] = "quarantined"
            continue

        if not rec_scar_id:
            continue
        scar = dict(rec)
        scar.setdefault("scar_id", rec_scar_id)
        scar.setdefault("hit_count", 1)
        if rec_scar_id not in by_id:
            order.append(rec_scar_id)
        by_id[rec_scar_id] = scar

    return [by_id[sid] for sid in order]


def _compile_graveyard_index_stdlib(gy_path: Path, index_path: Path) -> dict[str, Any]:
    scars = _materialize_graveyard_v2_stdlib(gy_path)
    active: list[dict[str, Any]] = []
    for scar in scars:
        if str(scar.get("antibody_state") or "").strip().lower() != "active":
            continue
        if scar.get("quarantined") is True:
            continue
        if scar.get("superseded_by"):
            continue
        active.append(scar)
        if len(active) >= MAX_ACTIVE_SCARS_CAP:
            break

    by_tool: dict[str, list[str]] = {}
    by_glob_prefix: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}
    regex_candidates: list[dict[str, Any]] = []

    def _add_map(mapping: dict[str, list[str]], key: str, sid: str) -> None:
        if not key:
            return
        bucket = mapping.setdefault(key, [])
        if sid not in bucket:
            bucket.append(sid)

    for scar in active:
        sid = str(scar.get("scar_id") or scar.get("id") or "").strip()
        if not sid:
            continue
        matcher = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        for tool in matcher.get("tools") or []:
            _add_map(by_tool, str(tool).strip(), sid)
        for glob in matcher.get("file_globs") or scar.get("owned_globs") or []:
            norm = str(glob).replace("\\", "/").strip()
            if norm:
                prefix = norm.split("/", 1)[0]
                _add_map(by_glob_prefix, prefix, sid)
        symptom = str(scar.get("symptom_pattern") or scar.get("summary") or "").lower()
        for tok in _INDEX_TOKEN_RE.findall(symptom)[:20]:
            _add_map(by_token, tok, sid)
        for sym in matcher.get("symbols") or []:
            _add_map(by_token, str(sym).lower(), sid)
        cmd_re = str(matcher.get("command_regex") or "").strip()
        if cmd_re:
            regex_candidates.append(
                {
                    "scar_id": sid,
                    "command_regex": cmd_re,
                    "symptom_pattern": str(scar.get("symptom_pattern") or scar.get("summary") or ""),
                }
            )

    index_obj: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "built_utc": _utc_now_iso(),
        "active_count": len(active),
        "max_active_cap": MAX_ACTIVE_SCARS_CAP,
        "scars": active,
        "by_tool": {k: sorted(v) for k, v in sorted(by_tool.items())},
        "by_glob_prefix": {k: sorted(v) for k, v in sorted(by_glob_prefix.items())},
        "by_token": {k: sorted(v) for k, v in sorted(by_token.items())},
        "regex_candidates": regex_candidates,
    }
    _atomic_write_json(index_path, index_obj)
    return index_obj


def ingest_failure_to_graveyard(
    result: dict[str, Any],
    raw_text: str,
    repo_root: str | Path,
    *,
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> dict[str, Any]:
    """Ingest a classified CI failure into `.ops/graveyard.jsonl` v2.0 and compile the scar index."""
    root = Path(repo_root).resolve()
    gy_path = root / GRAVEYARD_JSONL_RELPATH
    index_path = root / GRAVEYARD_INDEX_RELPATH

    parsed_failures = parse_pytest_failures(raw_text)
    nodeids: list[str] = parsed_failures["nodeids"]
    failure_count: int = parsed_failures["failure_count"]

    failure_class = str(result.get("failure_class") or "unknown")
    severity = SEVERITY_BY_FAILURE_CLASS.get(failure_class, "P2")
    anchors = [str(a) for a in (result.get("anchors") or []) if str(a).strip()]
    evidence_snippet = str(result.get("evidence_snippet") or "").strip()
    reason = str(result.get("reason") or f"CI failure class: {failure_class}").strip()
    verification_command = str(result.get("verification_command") or "pytest").strip()

    file_globs = _extract_file_globs(anchors, nodeids)
    tools = ["run_command"]
    symbols = _extract_symbols(failure_class, nodeids, evidence_snippet)

    symptom_source = evidence_snippet or (nodeids[0] if nodeids else failure_class)
    symptom_pattern = _normalize_symptom_text(symptom_source, max_len=240)
    loader = graveyard_graph_loader if graveyard_graph_loader is not None else _load_graveyard_graph_module
    fingerprint = compute_fingerprint(
        symptom_pattern,
        file_globs=file_globs,
        tools=tools,
        symbols=symbols,
        source="ci_failure",
        graveyard_graph_loader=loader,
    )
    digest = fingerprint.split(":", 1)[1]
    scar_id = f"scar-{digest[:12]}"

    evidence_excerpt = "\n".join(
        part
        for part in (
            evidence_snippet,
            " ".join(nodeids),
            raw_text[:2000],
        )
        if part
    )
    falsifying_receipt = compute_falsifying_receipt(evidence_excerpt)
    trigger_matcher = _build_trigger_matcher(failure_class, verification_command, file_globs, symbols)
    antibody_advice = f"Check {failure_class}: run `{verification_command}` and verify root cause."[:MAX_ADVICE_CHARS]
    now_iso = _utc_now_iso()

    gg = loader()
    gg_compile = getattr(gg, "compile_graveyard_index", None) if gg is not None else None
    gg_record = getattr(gg, "record_graveyard_scar", None) if gg is not None else None
    index_compiled = False
    hit_count = 1
    antibody_state = "active" if severity in ("P0", "P1") else "candidate"

    with _GRAVEYARD_LOCK:
        existing = _materialize_graveyard_v2_stdlib(gy_path)
        matched_scar: dict[str, Any] | None = None
        for scar in existing:
            if (
                str(scar.get("fingerprint") or "") == fingerprint
                or str(scar.get("scar_id") or scar.get("id") or "") == scar_id
            ):
                matched_scar = scar
                break

        if matched_scar is not None:
            scar_id = str(matched_scar.get("scar_id") or matched_scar.get("id") or scar_id)
            prev_hits = int(matched_scar.get("hit_count") or 1)
            hit_count = prev_hits + 1
            prev_sev = str(matched_scar.get("severity") or severity)
            antibody_state = "active" if (hit_count >= 2 or prev_sev in ("P0", "P1")) else "candidate"
            hit_event: dict[str, Any] = {
                "schema_version": GRAVEYARD_SCHEMA_VERSION,
                "event": "hit",
                "scar_id": scar_id,
                "target_id": scar_id,
                "fingerprint": fingerprint,
                "hit_count": hit_count,
                "antibody_state": antibody_state,
                "falsifying_receipt": falsifying_receipt,
                "last_seen_utc": now_iso,
                "created_utc": now_iso,
            }
            _append_jsonl_line(gy_path, hit_event)
        else:
            wrote_via_gg = False
            if callable(gg_record):
                try:
                    sig = inspect.signature(gg_record)
                    params = set(sig.parameters)
                    if {"fingerprint", "trigger_matcher", "severity", "antibody_state"} <= params:
                        rec = gg_record(
                            root,
                            summary=symptom_pattern,
                            trust_tier="receipt_verified",
                            falsifying_receipt=falsifying_receipt,
                            owned_globs=file_globs,
                            tags=[failure_class, "ci_failure"],
                            scar_id=scar_id,
                            fingerprint=fingerprint,
                            source="ci_failure",
                            antibody_state=antibody_state,
                            severity=severity,
                            symptom_pattern=symptom_pattern,
                            trigger_matcher=trigger_matcher,
                            antibody_advice=antibody_advice,
                            reason=reason,
                            hit_count=1,
                        )
                        if isinstance(rec, dict):
                            scar_id = str(rec.get("scar_id") or rec.get("id") or scar_id)
                            fingerprint = str(rec.get("fingerprint") or fingerprint)
                            antibody_state = str(rec.get("antibody_state") or antibody_state)
                            wrote_via_gg = True
                except (TypeError, ValueError, OSError, RuntimeError, AttributeError) as exc:
                    _LOG.debug("graveyard_graph.record_graveyard_scar fallback: %s", exc)
                    wrote_via_gg = False

            if not wrote_via_gg:
                scar_record: dict[str, Any] = {
                    "schema_version": GRAVEYARD_SCHEMA_VERSION,
                    "id": scar_id,
                    "scar_id": scar_id,
                    "fingerprint": fingerprint,
                    "source": "ci_failure",
                    "antibody_state": antibody_state,
                    "severity": severity,
                    "symptom_pattern": symptom_pattern,
                    "summary": symptom_pattern,
                    "trigger_matcher": trigger_matcher,
                    "owned_globs": file_globs,
                    "tags": [failure_class, "ci_failure"],
                    "antibody_advice": antibody_advice,
                    "repro_test_path": None,
                    "valid_from": now_iso,
                    "valid_to": None,
                    "superseded_by": None,
                    "expiry_condition": f"resolved_in_ci:{failure_class}",
                    "reason": reason,
                    "hit_count": 1,
                    "prevented_count": 0,
                    "last_seen_utc": now_iso,
                    "trust_tier": "receipt_verified",
                    "receipt_verified": True,
                    "falsifying_receipt": falsifying_receipt,
                    "quarantined": False,
                    "created_utc": now_iso,
                }
                _append_jsonl_line(gy_path, scar_record)

        if callable(gg_compile):
            try:
                gg_compile(root)
                if index_path.is_file():
                    idx_data = json.loads(index_path.read_text(encoding="utf-8"))
                    idx_ids = {
                        str(s.get("scar_id") or s.get("id") or "")
                        for s in (idx_data.get("scars") or [])
                    }
                    index_compiled = not (antibody_state == "active" and scar_id not in idx_ids)
            except (TypeError, ValueError, OSError, RuntimeError, json.JSONDecodeError) as exc:
                _LOG.debug("graveyard_graph.compile_graveyard_index fallback: %s", exc)
                index_compiled = False
        if not index_compiled:
            _compile_graveyard_index_stdlib(gy_path, index_path)
            index_compiled = True

    return {
        "scar_id": scar_id,
        "fingerprint": fingerprint,
        "falsifying_receipt": falsifying_receipt,
        "hit_count": hit_count,
        "antibody_state": antibody_state,
        "index_compiled": index_compiled,
        "graveyard_path": str(gy_path),
        "index_path": str(index_path),
        "nodeids": nodeids,
        "failure_count": failure_count,
    }


def _copy_cure_template(family_id: str) -> dict[str, Any]:
    raw = FAILURE_FAMILY_CATALOG.get(family_id, FAILURE_FAMILY_CATALOG["unknown"])
    return {
        "offending_gap": str(raw["offending_gap"]),
        "recommended_permanent_fix": str(raw["recommended_permanent_fix"]),
        "target_files": list(raw["target_files"]),
    }


def _coerce_pr_number(value: Any) -> int | Any:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
        return stripped or None
    return value


def _parse_occurrence_timestamp(record: dict[str, Any]) -> float | None:
    for key in ("observed_utc", "timestamp_utc", "observed_ts"):
        raw = record.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            try:
                return float(text)
            except ValueError:
                pass
            try:
                iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
                dt = datetime.fromisoformat(iso_text)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def record_friction_family_occurrence(
    repo_root: str | Path,
    occurrence: dict[str, Any],
) -> dict[str, Any]:
    """Append a deduplicated friction family occurrence to `.ops/friction_families.jsonl`."""
    path = Path(repo_root).resolve() / FRICTION_FAMILIES_RELPATH
    occ = occurrence if isinstance(occurrence, dict) else {}

    family_id = str(occ.get("family_id") or "unknown").strip() or "unknown"
    pr_number = _coerce_pr_number(occ.get("pr_number"))
    head_sha = str(occ.get("head_sha") or "").strip()
    branch = str(occ.get("branch") or "").strip()
    check_name = str(occ.get("check_name") or occ.get("primary_check") or "").strip()
    anchors = [str(a).strip() for a in (occ.get("anchors") or []) if str(a).strip()]
    symptom = str(occ.get("symptom") or "").strip()[:300]
    owner_cid = str(occ.get("owner_cid") or "").strip()
    observed_utc = str(occ.get("observed_utc") or _utc_now_iso()).strip()
    fingerprint = str(occ.get("fingerprint") or "").strip()
    default_key = f"{family_id}:{pr_number}:{head_sha}"
    occurrence_key = str(occ.get("occurrence_key") or default_key).strip() or default_key

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "family_id": family_id,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "branch": branch,
        "check_name": check_name,
        "anchors": anchors,
        "symptom": symptom,
        "owner_cid": owner_cid,
        "observed_utc": observed_utc,
        "fingerprint": fingerprint,
        "occurrence_key": occurrence_key,
    }

    with _FRICTION_FAMILIES_LOCK:
        for existing in _load_graveyard_records_stdlib(path):
            existing_family = str(existing.get("family_id") or "unknown").strip() or "unknown"
            existing_pr = _coerce_pr_number(existing.get("pr_number"))
            existing_sha = str(existing.get("head_sha") or "").strip()
            existing_default_key = f"{existing_family}:{existing_pr}:{existing_sha}"
            existing_key = str(existing.get("occurrence_key") or existing_default_key).strip()
            if existing_key == occurrence_key:
                return {
                    "recorded": False,
                    "deduplicated": True,
                    "occurrence_key": occurrence_key,
                    "record": existing,
                    "path": str(path),
                }

        _append_jsonl_line(path, record)

    return {
        "recorded": True,
        "deduplicated": False,
        "occurrence_key": occurrence_key,
        "record": record,
        "path": str(path),
    }


def synthesize_systemic_cure_proposals(
    repo_root: str | Path,
    *,
    min_occurrences: int = 2,
    window_hours: float = 24.0,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Aggregate recent friction family occurrences and emit systemic cure proposals."""
    path = Path(repo_root).resolve() / FRICTION_FAMILIES_RELPATH
    reference_ts = float(time.time() if now_ts is None else now_ts)
    cutoff_ts = reference_ts - (max(0.0, float(window_hours)) * 3600.0)
    threshold = max(1, int(min_occurrences))

    seen_keys: set[str] = set()
    by_family: dict[str, list[dict[str, Any]]] = {}

    for rec in _load_graveyard_records_stdlib(path):
        ts = _parse_occurrence_timestamp(rec)
        if ts is None or ts < cutoff_ts:
            continue
        family_id = str(rec.get("family_id") or "unknown").strip() or "unknown"
        pr_number = _coerce_pr_number(rec.get("pr_number"))
        head_sha = str(rec.get("head_sha") or "").strip()
        occ_key = str(rec.get("occurrence_key") or f"{family_id}:{pr_number}:{head_sha}").strip()
        if occ_key in seen_keys:
            continue
        seen_keys.add(occ_key)
        by_family.setdefault(family_id, []).append(rec)

    synthesized_utc = _utc_now_iso()
    proposals: list[dict[str, Any]] = []
    for family_id, occurrences in by_family.items():
        count = len(occurrences)
        if count < threshold:
            continue

        prs_set: set[Any] = set()
        branches_set: set[str] = set()
        checks_set: set[str] = set()
        anchors_list: list[str] = []
        anchors_seen: set[str] = set()

        for rec in occurrences:
            pr_val = _coerce_pr_number(rec.get("pr_number"))
            if pr_val is not None:
                prs_set.add(pr_val)
            branch_val = str(rec.get("branch") or "").strip()
            if branch_val:
                branches_set.add(branch_val)
            check_val = str(rec.get("check_name") or rec.get("primary_check") or "").strip()
            if check_val:
                checks_set.add(check_val)
            for raw_anchor in rec.get("anchors") or []:
                anchor = str(raw_anchor).strip()
                if anchor and anchor not in anchors_seen:
                    anchors_seen.add(anchor)
                    anchors_list.append(anchor)

        sorted_prs = sorted(prs_set, key=lambda x: (0, x) if isinstance(x, int) else (1, str(x)))
        template = _copy_cure_template(family_id)
        proposals.append(
            {
                "schema_version": SCHEMA_VERSION,
                "systemic_cure_needed": True,
                "family_id": family_id,
                "occurrence_count": count,
                "affected_prs": sorted_prs,
                "affected_branches": sorted(branches_set),
                "affected_checks": sorted(checks_set),
                "sample_anchors": anchors_list[:10],
                "offending_gap": template["offending_gap"],
                "recommended_permanent_fix": template["recommended_permanent_fix"],
                "target_files": list(template["target_files"]),
                "suggested_ticket_title": f"[Meta-RSI] Eradicate recurring failure family: {family_id} ({count} hits)",
                "synthesized_utc": synthesized_utc,
            }
        )

    proposals.sort(key=lambda item: (-int(item["occurrence_count"]), str(item["family_id"])))
    return proposals
