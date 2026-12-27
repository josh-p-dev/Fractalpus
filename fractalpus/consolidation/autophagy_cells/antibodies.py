"""Graveyard antibody emission (v2.0 HarvestedScar-compatible JSONL records)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.effective_work import DEFAULT_MIN_FAIR_EVAL_INVOCATIONS

from ._common import (
    ACTIVE_LOW_EFFECT_TAG,
    BORAX_SHELFWARE_TAG,
    DEFAULT_AUTOPHAGY_TTL_DAYS,
    DEFAULT_AUTOPHAGY_TTL_WAVES,
    INTEGRATION_GAP_TAG,
    UNREALIZED_POTENTIAL_TAG,
    _atomic_write_text,
    _canonical_json,
    _f,
    _format_utc,
    _normalize_relpath,
    _truncate,
    _utc_now,
)
from .eligibility import _discover_core_organ_probes, _resolve_organ_probe_path
from .ssot_drift import _suggested_symbol


def _extract_finding_lists(
    findings: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    raw_cement = findings.get("cement_tests")
    if isinstance(raw_cement, Mapping):
        cement_list = list(raw_cement.get("cement_tests") or [])
    elif isinstance(raw_cement, list):
        cement_list = list(raw_cement)
    else:
        cement_list = []

    raw_drift = findings.get("ssot_drift")
    if isinstance(raw_drift, Mapping):
        drift_list = list(raw_drift.get("literal_drifts") or [])
    elif isinstance(findings.get("literal_drifts"), list):
        drift_list = list(findings.get("literal_drifts") or [])
    else:
        drift_list = []

    return cement_list, drift_list


def _extract_borax_shelfware_list(
    findings: Mapping[str, Any],
) -> list[dict[str, Any]]:
    raw_shelfware = findings.get("borax_shelfware")
    if isinstance(raw_shelfware, Mapping):
        return list(
            raw_shelfware.get("borax_shelfware_organs")
            or raw_shelfware.get("shelfware_organs")
            or []
        )
    if isinstance(raw_shelfware, list):
        return list(raw_shelfware)
    if isinstance(findings.get("borax_shelfware_organs"), list):
        return list(findings.get("borax_shelfware_organs") or [])
    if isinstance(findings.get("shelfware_organs"), list):
        return list(findings.get("shelfware_organs") or [])
    return []


def _coerce_invoked_int(raw: Any) -> int | None:
    """Strictly coerce non-bool numeric invocation counts (including numeric strings)."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, float):
        return int(raw) if raw >= 0 and raw.is_integer() else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = int(text)
        except ValueError:
            return None
        return val if val >= 0 else None
    return None


def _is_blocked_from_compost_plan(item: Mapping[str, Any]) -> bool:
    """Fail-closed Pillar 4 guard: require positive fair invocations AND comparative justification."""
    classification = str(item.get("classification") or "").strip().upper()
    if classification in {UNREALIZED_POTENTIAL_TAG, INTEGRATION_GAP_TAG, ACTIVE_LOW_EFFECT_TAG}:
        return True
    utilization_state = str(item.get("utilization_state") or "").strip().upper()
    if utilization_state in {UNREALIZED_POTENTIAL_TAG, INTEGRATION_GAP_TAG}:
        return True
    action = str(item.get("recommended_action") or "").strip().lower()
    if action in {"diagnose_and_integrate", "investigate_and_comparatively_evaluate"}:
        return True
    if item.get("compost_candidate") is False:
        return True

    saw_invoked_key = False
    max_invoked = -1
    for key in ("total_invoked", "invoked", "invoked_count"):
        if key in item:
            saw_invoked_key = True
            val = _coerce_invoked_int(item.get(key))
            if val is None or val <= 0:
                return True
            max_invoked = max(max_invoked, val)
    if not saw_invoked_key or max_invoked < DEFAULT_MIN_FAIR_EVAL_INVOCATIONS:
        return True

    comp_ev = item.get("comparative_evidence")
    if isinstance(comp_ev, Mapping):
        return comp_ev.get("retirement_justified") is not True
    reason_str = str(item.get("reason") or "").strip()
    if reason_str.startswith("fair_eval_comparative_retirement:"):
        return False
    # Fail closed when comparative retirement evidence is absent.
    return True


def _compute_entropy_score(
    cement_list: Sequence[Mapping[str, Any]],
    drift_list: Sequence[Mapping[str, Any]],
    borax_shelfware_list: Sequence[Mapping[str, Any]] = (),
) -> float:
    score = len(cement_list) * 1.0 + len(borax_shelfware_list) * 1.0
    for item in drift_list:
        if item.get("kind") == "filename_tuple":
            score += 0.5
        else:
            file_count = int(item.get("file_count", 2))
            score += 0.25 * max(1, file_count - 1)
    return round(score, 4)


def _build_scar_record(
    *,
    kind: str,
    fingerprint: str,
    severity: str,
    title: str,
    symptom: str,
    symptom_pattern: str,
    advice: str,
    do_instead: str,
    file_line: str,
    globs: list[str],
    tags: list[str],
    ttl_days: int,
    ttl_waves: int,
    now_dt: datetime,
) -> dict[str, Any]:
    scar_id = f"scar-autophagy-{fingerprint[:12]}"
    created_utc = _f("_format_utc", _format_utc)(now_dt)
    expires_utc = _f("_format_utc", _format_utc)(now_dt + timedelta(days=int(ttl_days)))
    receipt_hash = hashlib.sha256(
        f"{scar_id}|{fingerprint}|{file_line}|{title}".encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "2.0",
        "event": "scar_recorded",
        "id": scar_id,
        "scar_id": scar_id,
        "fingerprint": fingerprint,
        "created_utc": created_utc,
        "valid_from": created_utc,
        "expires_utc": expires_utc,
        "valid_to": expires_utc,
        "ttl_days": int(ttl_days),
        "ttl_waves": int(ttl_waves),
        "invalid_at": None,
        "superseded_by": None,
        "trust_tier": "receipt_verified",
        "state": "active",
        "status": "active",
        "antibody_state": "active",
        "active": True,
        "severity": severity,
        "source": "sleep_autophagy",
        "title": title,
        "symptom": symptom,
        "symptom_pattern": symptom_pattern,
        "antibody_advice": _f("_truncate", _truncate)(advice, 200),
        "do_instead": _f("_truncate", _truncate)(do_instead, 200),
        "falsifying_receipt_sha256": receipt_hash,
        "falsifying_receipt": receipt_hash,
        "file_line": file_line,
        "command": "python -m fractalpus.consolidation.autophagy",
        "exit_code": 0,
        "globs": globs,
        "owned_globs": globs,
        "tags": tags,
        "tools": [],
        "trigger_matcher": f"{kind}:{symptom_pattern}",
        "hit_count": 1,
        "prevented_count": 0,
        "override_count": 0,
        "firing_count": 0,
    }


def emit_graveyard_antibodies(
    ops_dir: Path | str,
    findings: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    ttl_days: int = DEFAULT_AUTOPHAGY_TTL_DAYS,
    ttl_waves: int = DEFAULT_AUTOPHAGY_TTL_WAVES,
) -> dict[str, Any]:
    """Emit idempotent v2.0 HarvestedScar JSONL records into graveyard.jsonl."""
    _ = repo_root
    ops_path = Path(ops_dir)
    graveyard_path = ops_path / "graveyard.jsonl"
    cement_list, drift_list = _extract_finding_lists(findings)
    shelfware_list = _extract_borax_shelfware_list(findings)
    discovered_probes = _f("_discover_core_organ_probes", _discover_core_organ_probes)() if shelfware_list else {}

    existing_ids: set[str] = set()
    existing_fps: set[str] = set()
    existing_raw = ""
    if graveyard_path.exists():
        existing_raw = graveyard_path.read_text(encoding="utf-8", errors="replace")
        for line in existing_raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, Mapping):
                for key in ("scar_id", "id"):
                    val = rec.get(key)
                    if isinstance(val, str) and val:
                        existing_ids.add(val)
                fp = rec.get("fingerprint")
                if isinstance(fp, str) and fp:
                    existing_fps.add(fp)

    now_dt = _f("_utc_now", _utc_now)()
    candidates: list[dict[str, Any]] = []

    for item in cement_list:
        path = _f("_normalize_relpath", _normalize_relpath)(item.get("path", ""))
        if not path:
            continue
        fp = hashlib.sha256(f"cement_test|{path}".encode("utf-8")).hexdigest()
        severity = str(item.get("severity") or "P2")
        churn_ratio = item.get("churn_ratio", 0.0)
        candidates.append(
            _f("_build_scar_record", _build_scar_record)(
                kind="cement_test",
                fingerprint=fp,
                severity=severity,
                title=f"Cement test churn: {path}",
                symptom=f"{path} edited in unrelated refactors (ratio={churn_ratio})",
                symptom_pattern=path,
                advice=f"Stop coupling {path} to internal refactors; test public behavior contracts.",
                do_instead=f"Refactor {path} to assert stable interfaces or replace brittle mocks.",
                file_line=f"{path}:1",
                globs=[path],
                tags=["autophagy", "cement_test"],
                ttl_days=ttl_days,
                ttl_waves=ttl_waves,
                now_dt=now_dt,
            )
        )

    for item in drift_list:
        kind = str(item.get("kind") or "literal")
        value = str(item.get("value") or "")
        owner = _f("_normalize_relpath", _normalize_relpath)(item.get("ssot_owner") or "")
        symbol = str(item.get("suggested_symbol") or _f("_suggested_symbol", _suggested_symbol)(kind, value))
        if not value:
            continue
        fp = hashlib.sha256(f"ssot_drift|{kind}|{value}".encode("utf-8")).hexdigest()
        occs = list(item.get("occurrences") or [])
        globs = sorted({_f("_normalize_relpath", _normalize_relpath)(o.get("path", "")) for o in occs if o.get("path")})
        first_line = occs[0].get("line", 1) if occs else 1
        file_line = f"{owner or (globs[0] if globs else 'unknown')}:{first_line}"
        candidates.append(
            _f("_build_scar_record", _build_scar_record)(
                kind="ssot_drift",
                fingerprint=fp,
                severity="P2",
                title=f"SSOT literal drift ({kind}): {symbol}",
                symptom=f"{kind} literal '{value}' duplicated across {item.get('file_count', len(globs))} files",
                symptom_pattern=value,
                advice=f"Import {symbol} from {owner} instead of duplicating {kind} literal.",
                do_instead=f"Centralize '{value}' as {symbol} in {owner} and reuse it.",
                file_line=file_line,
                globs=globs,
                tags=["autophagy", "ssot_drift", kind],
                ttl_days=ttl_days,
                ttl_waves=ttl_waves,
                now_dt=now_dt,
            )
        )

    for item in shelfware_list:
        if _is_blocked_from_compost_plan(item):
            continue
        organ_id = str(item.get("organ_id") or item.get("id") or "").strip()
        if not organ_id:
            continue
        fp = hashlib.sha256(f"borax_shelfware|{organ_id}".encode("utf-8")).hexdigest()
        zero_waves = int(item.get("consecutive_zero_effective_waves", 0))
        probe_path = _f("_normalize_relpath", _normalize_relpath)(
            item.get("path") or _f("_resolve_organ_probe_path", _resolve_organ_probe_path)(organ_id, discovered_probes)
        )
        candidates.append(
            _f("_build_scar_record", _build_scar_record)(
                kind="borax_shelfware",
                fingerprint=fp,
                severity="P1",
                title=f"Borax shelfware organ: {organ_id}",
                symptom=(
                    f"Organ '{organ_id}' recorded 0 effective outcomes across "
                    f"{zero_waves} consecutive waves"
                ),
                symptom_pattern=organ_id,
                advice=(
                    f"Compost or wire organ '{organ_id}' so it delivers measurable verified benefit."
                ),
                do_instead=(
                    f"Retire shelfware organ '{organ_id}' via borax_compost or record verified benefit."
                ),
                file_line=f"{probe_path}:1",
                globs=[probe_path],
                tags=["autophagy", "borax_shelfware", BORAX_SHELFWARE_TAG],
                ttl_days=ttl_days,
                ttl_waves=ttl_waves,
                now_dt=now_dt,
            )
        )

    to_append: list[dict[str, Any]] = []
    deduped_count = 0
    seen_ids = set(existing_ids)
    seen_fps = set(existing_fps)

    for rec in candidates:
        rid = rec["scar_id"]
        rfp = rec["fingerprint"]
        if rid in seen_ids or rfp in seen_fps:
            deduped_count += 1
            continue
        seen_ids.add(rid)
        seen_fps.add(rfp)
        to_append.append(rec)

    if not dry_run and to_append:
        appended_text = "\n".join(_f("_canonical_json", _canonical_json)(r) for r in to_append) + "\n"
        if existing_raw:
            base = existing_raw.replace("\r\n", "\n").replace("\r", "\n")
            if not base.endswith("\n"):
                base += "\n"
            final_text = base + appended_text
        else:
            final_text = appended_text
        _f("_atomic_write_text", _atomic_write_text)(graveyard_path, final_text)

    return {
        "graveyard_path": str(graveyard_path),
        "candidates_seen": len(candidates),
        "appended_count": len(to_append),
        "deduped_count": deduped_count,
        "dry_run": bool(dry_run),
        "scar_ids": [r["scar_id"] for r in to_append],
    }
