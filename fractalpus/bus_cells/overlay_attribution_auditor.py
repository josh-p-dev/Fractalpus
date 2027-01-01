"""Fail-closed overlay attribution coverage auditor for routing telemetry."""
from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class OverlayLaunchRecord:
    """Single launch record expected to have a matching attributed routing ledger entry."""

    launch_id: str
    role: str = ""
    overlay_id: str = ""
    conversation_id: str = ""
    timestamp_utc: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AttributionCoverageReport:
    """Fail-closed report summarizing overlay attribution and outcome linkage coverage."""

    total_launches: int
    matched_launches: int
    missing_launches: int
    coverage_ratio: float
    missing_launch_ids: tuple[str, ...]
    unattributed_overlay_count: int
    unlinked_outcome_rows: int
    compliant: bool
    audited_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_launches": self.total_launches,
            "matched_launches": self.matched_launches,
            "missing_launches": self.missing_launches,
            "coverage_ratio": self.coverage_ratio,
            "missing_launch_ids": list(self.missing_launch_ids),
            "unattributed_overlay_count": self.unattributed_overlay_count,
            "unlinked_outcome_rows": self.unlinked_outcome_rows,
            "compliant": self.compliant,
            "audited_utc": self.audited_utc,
        }


def _clean_str(val: Any) -> str:
    return val.strip() if isinstance(val, str) else ""


def _read_jsonl(path: pathlib.Path | str) -> tuple[list[dict[str, Any]], bool]:
    """Read a JSONL file, skipping blank lines. Returns (rows, ok)."""
    p = pathlib.Path(path)
    if not p.is_file():
        return [], False
    rows: list[dict[str, Any]] = []
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        return [], False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            return [], False
        if not isinstance(obj, dict):
            return [], False
        rows.append(obj)
    return rows, True


def _extract_overlay_id(entry: Mapping[str, Any]) -> str:
    direct = _clean_str(entry.get("overlay_id"))
    if direct:
        return direct
    input_features = entry.get("input_features")
    if isinstance(input_features, Mapping):
        nested = _clean_str(input_features.get("overlay_id"))
        if nested:
            return nested
    selected = entry.get("selected")
    if isinstance(selected, Mapping):
        nested = _clean_str(selected.get("overlay_id"))
        if nested:
            return nested
    return ""


def _extract_row_ids(row: Mapping[str, Any]) -> tuple[str, ...]:
    ids: list[str] = []
    for key in ("conversation_id", "receipt_id", "budget_reservation_id", "launch_id"):
        val = _clean_str(row.get(key))
        if val:
            ids.append(val)
    return tuple(ids)


def _normalize_launch(item: OverlayLaunchRecord | Mapping[str, Any]) -> OverlayLaunchRecord:
    if isinstance(item, OverlayLaunchRecord):
        return item
    return OverlayLaunchRecord(
        launch_id=_clean_str(item.get("launch_id")),
        role=_clean_str(item.get("role")),
        overlay_id=_clean_str(item.get("overlay_id")),
        conversation_id=_clean_str(item.get("conversation_id")),
        timestamp_utc=_clean_str(item.get("timestamp_utc")),
        metadata=dict(item.get("metadata") or {}) if isinstance(item.get("metadata"), Mapping) else {},
    )


def audit_overlay_attribution_coverage(
    launches: Sequence[OverlayLaunchRecord | Mapping[str, Any]],
    ledger_entries: Sequence[Mapping[str, Any]] | None = None,
    *,
    ledger_path: pathlib.Path | str | None = None,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    outcomes_path: pathlib.Path | str | None = None,
    min_coverage_ratio: float = 1.0,
) -> AttributionCoverageReport:
    """Audit launch-to-ledger overlay attribution coverage and outcome linkage (fail-closed)."""
    audited_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    ledger_ok = True
    eff_ledger: list[Mapping[str, Any]] = []
    if ledger_entries is not None:
        eff_ledger = [row for row in ledger_entries if isinstance(row, Mapping)]
    elif ledger_path is not None:
        loaded, ledger_ok = _read_jsonl(ledger_path)
        eff_ledger = loaded

    outcomes_ok = True
    eff_outcomes: list[Mapping[str, Any]] = []
    if outcomes is not None:
        eff_outcomes = [row for row in outcomes if isinstance(row, Mapping)]
    elif outcomes_path is not None:
        loaded_outcomes, outcomes_ok = _read_jsonl(outcomes_path)
        eff_outcomes = loaded_outcomes

    ledger_index: dict[str, list[Mapping[str, Any]]] = {}
    known_ids: set[str] = set()
    for row in eff_ledger:
        for rid in _extract_row_ids(row):
            ledger_index.setdefault(rid, []).append(row)
            known_ids.add(rid)

    norm_launches = [_normalize_launch(item) for item in launches]
    total_launches = len(norm_launches)
    matched_launches = 0
    missing_launch_ids: list[str] = []
    unattributed_overlay_count = 0

    for rec in norm_launches:
        lid = _clean_str(rec.launch_id)
        cid = _clean_str(rec.conversation_id)
        if lid:
            known_ids.add(lid)
        if cid:
            known_ids.add(cid)

        matching_rows: list[Mapping[str, Any]] = []
        if lid and lid in ledger_index:
            matching_rows.extend(ledger_index[lid])
        elif cid and cid in ledger_index:
            matching_rows.extend(ledger_index[cid])

        if not matching_rows:
            missing_launch_ids.append(lid or cid)
            continue

        if any(_extract_overlay_id(row) for row in matching_rows):
            matched_launches += 1
        else:
            unattributed_overlay_count += 1

    missing_launches = len(missing_launch_ids)
    coverage_ratio = 1.0 if total_launches == 0 else (matched_launches / total_launches)

    unlinked_outcome_rows = 0
    for out_row in eff_outcomes:
        out_cid = _clean_str(out_row.get("conversation_id"))
        out_rid = _clean_str(out_row.get("receipt_id"))
        if not ((out_cid and out_cid in known_ids) or (out_rid and out_rid in known_ids)):
            unlinked_outcome_rows += 1

    compliant = (
        ledger_ok
        and outcomes_ok
        and missing_launches == 0
        and unattributed_overlay_count == 0
        and unlinked_outcome_rows == 0
        and coverage_ratio >= min_coverage_ratio
    )

    return AttributionCoverageReport(
        total_launches=total_launches,
        matched_launches=matched_launches,
        missing_launches=missing_launches,
        coverage_ratio=coverage_ratio,
        missing_launch_ids=tuple(missing_launch_ids),
        unattributed_overlay_count=unattributed_overlay_count,
        unlinked_outcome_rows=unlinked_outcome_rows,
        compliant=compliant,
        audited_utc=audited_utc,
    )
