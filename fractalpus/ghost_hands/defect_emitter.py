"""Normalized dogfood defect record emitter, JSONL store, and deduplicator.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import json
import os
import warnings
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.defect_board_filer import labels_for_severity
from fractalpus.ghost_hands.defect_ticket import VALID_RECEIPT_KINDS, VALID_SEVERITIES
from fractalpus.ghost_hands.dogfood_redactor import (
    compute_defect_fingerprint,
    strip_forbidden_keys,
)

__all__ = [
    "build_dogfood_defect_record",
    "append_defect_jsonl",
    "load_defects_jsonl",
    "deduplicate_defects",
]

_SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    organ_id: str = "fractalpus.ghost_hands.defect_emitter",
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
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
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _fingerprint_for_record(record: Mapping[str, Any]) -> str:
    existing = record.get("fingerprint")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    return compute_defect_fingerprint(
        str(record.get("track", "")),
        str(record.get("defect_domain", "")),
        str(record.get("defect_class", "")),
        str(record.get("normalized_target", "")),
        str(record.get("step_or_action", "")),
        str(record.get("error_code_class", "")),
    )


def build_dogfood_defect_record(
    *,
    track: str,
    defect_domain: str,
    defect_class: str,
    severity: str,
    normalized_target: str,
    step_or_action: str,
    error_code_class: str,
    title: str = "",
    summary: str = "",
    observed_evidence: str = "",
    workaround: str = "",
    receipt_kind: str = "local_deterministic",
    jev_call_id: str | None = None,
    image_sha256: str | None = None,
    redacted_selector: str = "",
    synthetic_fixture_repro: str = "",
    honest_latency_ms: float | int | None = None,
    recommended_gh_v2_target: str = "",
    labels: Sequence[str] = (),
    epic: int = 1749,
    first_seen_utc: str | None = None,
    last_seen_utc: str | None = None,
    occurrence_count: int = 1,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a normalized, forbidden-key-stripped dogfood defect record."""
    sev = severity.upper().strip()
    if sev not in VALID_SEVERITIES:
        raise ValueError(f"invalid severity: {severity!r}; expected one of {sorted(VALID_SEVERITIES)}")

    if receipt_kind not in VALID_RECEIPT_KINDS:
        raise ValueError(
            f"invalid receipt_kind: {receipt_kind!r}; expected one of {sorted(VALID_RECEIPT_KINDS)}"
        )

    fp = compute_defect_fingerprint(
        track,
        defect_domain,
        defect_class,
        normalized_target,
        step_or_action,
        error_code_class,
    )
    first_seen = first_seen_utc if first_seen_utc else _utc_now_iso()
    last_seen = last_seen_utc if last_seen_utc else first_seen
    effective_labels = list(labels) if labels else labels_for_severity(sev)

    raw: dict[str, Any] = {
        "fingerprint": fp,
        "fingerprint_16": fp[:16],
        "track": track,
        "defect_domain": defect_domain,
        "defect_class": defect_class,
        "severity": sev,
        "normalized_target": normalized_target,
        "step_or_action": step_or_action,
        "error_code_class": error_code_class,
        "receipt_kind": receipt_kind,
        "jev_call_id": jev_call_id,
        "image_sha256": image_sha256,
        "redacted_selector": redacted_selector,
        "synthetic_fixture_repro": synthetic_fixture_repro,
        "honest_latency_ms": honest_latency_ms,
        "recommended_gh_v2_target": recommended_gh_v2_target,
        "title": title,
        "summary": summary,
        "observed_evidence": observed_evidence,
        "workaround": workaround,
        "labels": effective_labels,
        "epic": int(epic),
        "first_seen_utc": first_seen,
        "last_seen_utc": last_seen,
        "occurrence_count": int(occurrence_count),
    }
    if extra:
        for key, value in extra.items():
            raw[key] = value

    cleaned, _dropped = strip_forbidden_keys(raw)
    _emit_organ_decision_effect(
        action="build_dogfood_defect_record",
        consumer_id="fractalpus.ghost_hands.defect_board_filer.triage_and_file_defect",
        activation_mechanism="fractalpus.ghost_hands.defect_emitter:build_dogfood_defect_record",
        before="raw_defect_args",
        after=f"record:{sev}:{fp[:16]}",
        receipt_id=fp[:16],
        effective=True,
        ops_dir=None,
        detail={"severity": sev, "label_count": len(effective_labels)},
    )
    return cleaned


def append_defect_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    """Atomically append a single forbidden-key-stripped defect record to a JSONL file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleaned, _dropped = strip_forbidden_keys(dict(record))
    line = json.dumps(cleaned, ensure_ascii=False, sort_keys=True) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    _emit_organ_decision_effect(
        action="append_defect_jsonl",
        consumer_id="fractalpus.ghost_hands.defect_emitter.load_defects_jsonl",
        activation_mechanism="fractalpus.ghost_hands.defect_emitter:append_defect_jsonl",
        before="unpersisted_record",
        after=f"appended:{target.name}",
        receipt_id=str(cleaned.get("fingerprint_16") or cleaned.get("fingerprint") or target.name)[:16],
        effective=True,
        ops_dir=None,
        detail={"filename": target.name},
    )


def load_defects_jsonl(paths: Sequence[Path]) -> list[dict[str, Any]]:
    """Load defect records from JSONL files, skipping missing files and malformed lines."""
    records: list[dict[str, Any]] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    warnings.warn(
                        f"Skipping malformed JSONL line {path}:{lineno}: {exc}",
                        RuntimeWarning,
                        stacklevel=2,
                    )
                    continue
                if isinstance(item, dict):
                    records.append(item)
                else:
                    warnings.warn(
                        f"Skipping non-object JSONL line {path}:{lineno}",
                        RuntimeWarning,
                        stacklevel=2,
                    )
    _emit_organ_decision_effect(
        action="load_defects_jsonl",
        consumer_id="fractalpus.ghost_hands.defect_emitter.deduplicate_defects",
        activation_mechanism="fractalpus.ghost_hands.defect_emitter:load_defects_jsonl",
        before=f"paths:{len(paths)}",
        after=f"loaded:{len(records)}",
        receipt_id=f"load:{len(records)}",
        effective=bool(records),
        ops_dir=None,
        detail={"path_count": len(paths), "record_count": len(records)},
    )
    return records


def deduplicate_defects(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse records sharing the same fingerprint, summing occurrence counts."""
    merged: dict[str, dict[str, Any]] = {}
    for rec in records:
        fp = _fingerprint_for_record(rec)
        item = dict(rec)
        item["fingerprint"] = fp
        item["fingerprint_16"] = fp[:16]
        count = int(item.get("occurrence_count", 1) or 1)
        sev = str(item.get("severity", "P3")).upper().strip()
        if sev not in _SEVERITY_RANK:
            sev = "P3"
        item["severity"] = sev
        first_seen = item.get("first_seen_utc")
        last_seen = item.get("last_seen_utc") or first_seen

        if fp not in merged:
            item["occurrence_count"] = count
            if first_seen is not None:
                item["first_seen_utc"] = first_seen
            if last_seen is not None:
                item["last_seen_utc"] = last_seen
            merged[fp] = item
            continue

        cur = merged[fp]
        cur["occurrence_count"] = int(cur.get("occurrence_count", 1) or 1) + count

        cur_sev = str(cur.get("severity", "P3")).upper().strip()
        if _SEVERITY_RANK.get(sev, 99) < _SEVERITY_RANK.get(cur_sev, 99):
            cur["severity"] = sev

        if first_seen:
            cur_first = cur.get("first_seen_utc")
            if not cur_first or str(first_seen) < str(cur_first):
                cur["first_seen_utc"] = first_seen

        if last_seen:
            cur_last = cur.get("last_seen_utc")
            if not cur_last or str(last_seen) > str(cur_last):
                cur["last_seen_utc"] = last_seen

    deduped = sorted(
        merged.values(),
        key=lambda r: (_SEVERITY_RANK.get(str(r.get("severity", "P3")), 99), str(r["fingerprint"])),
    )
    _emit_organ_decision_effect(
        action="deduplicate_defects",
        consumer_id="fractalpus.ghost_hands.defect_board_filer.triage_and_file_defect",
        activation_mechanism="fractalpus.ghost_hands.defect_emitter:deduplicate_defects",
        before=f"records:{len(records)}",
        after=f"unique:{len(deduped)}",
        receipt_id=f"dedup:{len(records)}->{len(deduped)}",
        effective=bool(deduped),
        ops_dir=None,
        detail={"input_count": len(records), "unique_count": len(deduped)},
    )
    return deduped
