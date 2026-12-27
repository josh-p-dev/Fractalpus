"""Eligibility, live-event provenance, wave extraction, and organ probe helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import Any

from fractalpus.effective_work import (
    is_estimated_benefit,
    is_live_event,
    observed_savings,
)

from ._common import (
    PREVENTION_GUARD_ORGAN_IDS,
    _OBSERVED_BENEFIT_NUMERIC_KEYS,
    _f,
)


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


def _is_active_or_qualified(state: Any) -> bool:
    normalized = str(state or "ACTIVE").strip().upper()
    return normalized in {"ACTIVE", "QUALIFIED"}


def _count_trailing_non_dominating(history: Sequence[Mapping[str, Any]]) -> int:
    count = 0
    for entry in reversed(history):
        if not isinstance(entry, Mapping):
            continue
        dominates = entry.get("pareto_dominates")
        if dominates is None:
            dominates = entry.get("dominates")
        if dominates is None:
            dominates = entry.get("on_pareto_front")
        if bool(dominates):
            break
        count += 1
    return count


def _extract_explicit_non_dominating(record: Mapping[str, Any]) -> int | None:
    for key in ("consecutive_non_dominating_releases", "non_dominating_releases"):
        val = record.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return max(0, val)
    history = record.get("release_history")
    if isinstance(history, list) and history:
        return _f("_count_trailing_non_dominating", _count_trailing_non_dominating)(history)
    return None


def _build_overlay_release_histories(ops_path: Path) -> dict[str, list[dict[str, Any]]]:
    outcomes_path = ops_path / "specialization" / "role_outcomes.jsonl"
    if not outcomes_path.is_file():
        outcomes_path = ops_path / "role_outcomes.jsonl"
    records = _f("_read_jsonl_records", _read_jsonl_records)(outcomes_path)
    per_overlay: dict[str, dict[str, bool]] = {}
    for rec in records:
        tag = str(rec.get("release_tag") or rec.get("release") or "").strip()
        if not tag:
            continue
        raw_ids = rec.get("overlay_ids")
        if isinstance(raw_ids, list):
            ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        elif rec.get("overlay_id"):
            ids = [str(rec["overlay_id"]).strip()]
        else:
            ids = []
        dominates = bool(rec.get("pareto_dominates") or rec.get("dominates"))
        for oid in ids:
            bucket = per_overlay.setdefault(oid, {})
            bucket[tag] = bucket.get(tag, False) or dominates
    return {
        oid: [{"release_tag": tag, "pareto_dominates": dom} for tag, dom in tags.items()]
        for oid, tags in per_overlay.items()
    }


def _collect_organ_entries(ops_path: Path) -> dict[str, dict[str, Any]]:
    sources = (
        ops_path / "consolidation" / "organ_release_history.jsonl",
        ops_path / "specialization" / "organ_metrics.jsonl",
        ops_path / "evolution" / "state" / "pareto_leaderboard.jsonl",
    )
    organs: dict[str, dict[str, Any]] = {}
    for source in sources:
        for rec in _f("_read_jsonl_records", _read_jsonl_records)(source):
            item_id = str(
                rec.get("organ_id")
                or rec.get("smartscript_id")
                or rec.get("script_id")
                or rec.get("id")
                or rec.get("name")
                or ""
            ).strip()
            if not item_id:
                continue
            raw_kind = str(rec.get("kind") or rec.get("type") or "").strip().lower()
            kind = "smartscript" if "smartscript" in raw_kind or "smartscript" in item_id.lower() else "organ"
            state = str(rec.get("state") or rec.get("status") or "ACTIVE").strip().upper() or "ACTIVE"
            entry = organs.setdefault(
                item_id,
                {
                    "id": item_id,
                    "kind": kind,
                    "state": state,
                    "explicit": None,
                    "explicit_invoked": None,
                    "history": [],
                },
            )
            entry["kind"] = kind
            entry["state"] = state
            if "invoked" in rec or "invoked_count" in rec:
                inv_c = _f("_coerce_nonneg_int", _coerce_nonneg_int)(
                    rec.get("invoked") if "invoked" in rec else rec.get("invoked_count")
                )
                if inv_c is not None:
                    prev_inv = entry["explicit_invoked"]
                    entry["explicit_invoked"] = inv_c if prev_inv is None else prev_inv + inv_c
            explicit = _f("_extract_explicit_non_dominating", _extract_explicit_non_dominating)(rec)
            if explicit is not None:
                entry["explicit"] = explicit
            elif rec.get("release_tag") or rec.get("release"):
                dom = rec.get("pareto_dominates")
                if dom is None:
                    dom = rec.get("dominates")
                if dom is None:
                    dom = rec.get("on_pareto_front")
                if dom is None:
                    dom = rec.get("is_pareto_optimal")
                entry["history"].append(
                    {
                        "release_tag": str(rec.get("release_tag") or rec.get("release")),
                        "pareto_dominates": bool(dom),
                    }
                )
    return organs


def _make_stagnant_candidate(
    item_id: str,
    kind: str,
    state: str,
    count: int,
    threshold: int,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "kind": kind,
        "current_state": state,
        "consecutive_non_dominating_releases": count,
        "max_non_dominating_releases": threshold,
        "compost_candidate": True,
        "recommended_state": "RETIRED",
        "reason": f"non_dominating_for_{count}_consecutive_releases",
    }


def _is_positive_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (isinstance(value, int) or math.isfinite(value))
        and value > 0
    )


def _coerce_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return None


def is_prevention_guard(
    organ_id: str,
    record: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if an organ is a Bucket-A / security prevention guard exempt from 0-attack compost."""
    norm_id = str(organ_id or "").strip().lower().removeprefix("organ:").strip()
    if norm_id in _f("PREVENTION_GUARD_ORGAN_IDS", PREVENTION_GUARD_ORGAN_IDS):
        return True
    if isinstance(record, Mapping):
        for container in (record, record.get("detail"), record.get("provenance")):
            if not isinstance(container, Mapping):
                continue
            if str(container.get("organ_role") or "").strip().lower() == "prevention_guard":
                return True
            if str(container.get("bucket") or "").strip().upper() == "A":
                return True
            if container.get("safety_guard") is True:
                return True
    return False


def has_observed_benefit(rec: Mapping[str, Any]) -> bool:
    """Return True when a ledger/history row demonstrates concrete positive benefit (never elapsed-only or estimated)."""
    sources = [
        container
        for container in (rec, rec.get("detail"), rec.get("provenance"))
        if isinstance(container, Mapping)
    ]
    if any(
        _f("is_estimated_benefit", is_estimated_benefit)(src)
        or src.get("effective") == 0
        or src.get("effective_count") == 0
        for src in sources
    ):
        return False
    if _f("observed_savings", observed_savings)(rec):
        return True
    is_positive = _f("_is_positive_finite_number", _is_positive_finite_number)
    numeric_keys = _f("_OBSERVED_BENEFIT_NUMERIC_KEYS", _OBSERVED_BENEFIT_NUMERIC_KEYS)
    has_explicit_measured_key = any("measured_benefit" in src for src in sources)
    measured_dicts = [
        src["measured_benefit"]
        for src in sources
        if "measured_benefit" in src and isinstance(src.get("measured_benefit"), Mapping)
    ]
    if has_explicit_measured_key:
        for measured in measured_dicts:
            if _f("is_estimated_benefit", is_estimated_benefit)(measured):
                continue
            if measured.get("blocked") is True:
                return True
            if any(is_positive(measured.get(k)) for k in numeric_keys):
                return True
        return False
    if any(src.get("dogfood") for src in sources):
        return False
    for src in sources:
        if src.get("blocked") is True:
            return True
        if any(is_positive(src.get(k)) for k in numeric_keys):
            return True
    return False


def is_live_autophagy_event(rec: Mapping[str, Any]) -> bool:
    """Return True when a ledger record has explicit live provenance ('live' or 'live_execution') and no synthetic flags."""
    if _f("is_live_event", is_live_event)(rec):
        return True
    provenance = rec.get("provenance")
    source = provenance.get("source") if isinstance(provenance, Mapping) else provenance
    if not isinstance(source, str) or source.strip().lower() not in {"live", "live_execution"}:
        return False
    return not any(
        data.get(flag)
        for data in (rec, provenance, rec.get("detail"))
        if isinstance(data, Mapping)
        for flag in ("dry_run", "fixture", "synthetic_test")
    )


def has_canary_verification(rec: Mapping[str, Any]) -> bool:
    """Return True ONLY when a ledger/history row carries explicit synthetic canary verification."""
    containers: list[Mapping[str, Any]] = []
    for base in (rec, rec.get("detail"), rec.get("provenance")):
        if isinstance(base, Mapping):
            containers.append(base)
            mb = base.get("measured_benefit")
            if isinstance(mb, Mapping):
                containers.append(mb)
    for container in containers:
        if (
            container.get("canary_verified") is True
            or container.get("synthetic_canary_passed") is True
            or container.get("canary_pass") is True
        ):
            return True
    return False


def _has_observed_benefit(rec: Mapping[str, Any]) -> bool:
    return _f("has_observed_benefit", has_observed_benefit)(rec)


def _discover_core_organ_probes() -> dict[str, dict[str, Any]]:
    """Dynamically discover required core organ probes without hardcoding IDs."""
    try:
        from fractalpus.organ_probes import get_organ_probe_registry
    except ImportError:
        return {}
    try:
        records = get_organ_probe_registry()
    except Exception:  # noqa: BLE001
        return {}
    discovered: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        oid = str(rec.get("id") or "").strip()
        if not oid:
            continue
        if not bool(rec.get("required", True)):
            continue
        if bool(rec.get("optional_until_merged", False)):
            continue
        discovered[oid] = dict(rec)
    return discovered


def _resolve_organ_probe_path(
    organ_id: str,
    discovered_probes: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    if discovered_probes and organ_id in discovered_probes:
        mod_name = str(discovered_probes[organ_id].get("module_name") or "").strip()
        if mod_name:
            if mod_name.startswith("fractalpus."):
                return mod_name.replace(".", "/") + ".py"
            return f"fractalpus/organ_probes/{mod_name}.py"
    return f"fractalpus/organ_probes/{organ_id}.py"


_WAVE_PREFIX_RE = re.compile(r"^(?:wave|rev)[-_][A-Za-z0-9._-]+$", re.IGNORECASE)
_NON_ORGAN_CAPABILITY_KINDS = frozenset({"smartscript", "skill", "mcp_tool", "command"})
_LIVE_PROVENANCE_SOURCES = frozenset({"live", "live_execution"})


def _is_non_live_or_synthetic_record(rec: Mapping[str, Any]) -> bool:
    """Return True when a ledger record is explicitly marked synthetic/non-live."""
    prov = rec.get("provenance")
    prov_dict = prov if isinstance(prov, Mapping) else None
    detail = rec.get("detail")
    detail_dict = detail if isinstance(detail, Mapping) else None
    for container in (rec, prov_dict, detail_dict):
        if isinstance(container, Mapping):
            if any(container.get(flag) for flag in ("dry_run", "fixture", "synthetic_test")):
                return True
    source = prov_dict.get("source") if isinstance(prov_dict, Mapping) else prov
    if isinstance(source, str):
        norm = source.strip().lower()
        if norm and norm not in _f("_LIVE_PROVENANCE_SOURCES", _LIVE_PROVENANCE_SOURCES):
            return True
    return False


def extract_wave_id(rec: Mapping[str, Any]) -> str:
    """Canonical SSOT extractor for real wave_id (never falls back to generic execution_id)."""
    for container in (rec, rec.get("detail"), rec.get("provenance")):
        if not isinstance(container, Mapping):
            continue
        for key in ("wave_id", "release_tag", "release"):
            val = container.get(key)
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
    exec_id = str(rec.get("execution_id") or "").strip()
    if exec_id and _f("_WAVE_PREFIX_RE", _WAVE_PREFIX_RE).match(exec_id):
        return exec_id
    return ""


def _extract_wave_id_from_record(rec: Mapping[str, Any]) -> str:
    return _f("extract_wave_id", extract_wave_id)(rec)


def _record_wave(
    wave_times: dict[str, datetime | None],
    wave_id: str,
    rec: Mapping[str, Any],
) -> None:
    # A replay of an old wave must not move it to the end of the timeline.
    first = wave_times.setdefault(wave_id, None)
    raw = rec.get("timestamp_utc") or rec.get("timestamp") or rec.get("ts_utc")
    if not isinstance(raw, str):
        return
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if first is None or stamp < first:
        wave_times[wave_id] = stamp


def _chronological_waves(wave_times: dict[str, datetime | None]) -> list[str]:
    # Legacy rows lack timestamps. Keep their natural sequence (wave-9 before
    # wave-10) and order the timestamped slots by actual time across sources.
    def natural_key(wave: str) -> list[tuple[int, str]]:
        return [
            (len(p.lstrip("0")), p.lstrip("0")) if p.isdecimal() else (0, p)
            for p in re.split(r"(\d+)", wave)
        ]

    waves = sorted(wave_times, key=natural_key)
    timed = [(stamp, w) for w in waves if (stamp := wave_times[w]) is not None]
    timed.sort(key=lambda item: item[0])
    ordered = iter(w for _, w in timed)
    return [next(ordered) if wave_times[w] is not None else w for w in waves]


def _add_organ_wave_counts(
    per_organ_waves: dict[str, dict[str, list[int]]],
    organ_id: str,
    wave_id: str,
    invoked_delta: int,
    effective_delta: int,
) -> None:
    organ_bucket = per_organ_waves.setdefault(organ_id, {})
    counts = organ_bucket.setdefault(wave_id, [0, 0])
    counts[0] += max(0, int(invoked_delta))
    counts[1] += max(0, int(effective_delta))
